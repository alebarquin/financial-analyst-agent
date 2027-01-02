"use client";

import {
  Ban,
  BrainCircuit,
  CircleCheck,
  Coins,
  FlaskConical,
  GitCompare,
  History,
  LayoutDashboard,
  Lock,
  LoaderCircle,
  LogOut,
  Mic,
  Play,
  RefreshCw,
  RotateCcw,
  Save,
  ScrollText,
  ShieldAlert,
  Siren,
  SlidersHorizontal,
  TriangleAlert,
  Workflow,
  Wrench,
  Zap,
} from "lucide-react";
import Link from "next/link";
import { useCallback, useEffect, useMemo, useState } from "react";
import { adminApi, api, ApiRequestError } from "@/lib/api";
import {
  CAP_FIELDS,
  COST_FIELDS,
  costErrors,
  diffConfigs,
  displayValue,
  editableOf,
  fieldLabel,
  modelsUsed,
  remediationErrors,
  toSaveRequest,
} from "@/lib/adminConfig";
import { ADMIN_TABS, adminTargetFromUrl, tabForAnchor, type AdminTab } from "@/lib/adminNav";
import { formatCostUsd, formatCount, formatDateTime, formatRelative, friendlyModelName } from "@/lib/format";
import { useAsync, useNow } from "@/lib/hooks";
import { faultModeLabel, formatCountdown, remainingSeconds } from "@/lib/incidents";
import { sloSummary } from "@/lib/slo";
import type {
  AdminConfigResponse,
  AdminRemediationsResponse,
  AdminRun,
  AnalystEffort,
  CatalogModel,
  ConfigChange,
  AnalysisKind,
  ConfigVersion,
  DryRunView,
  EditableAIConfig,
  FaultStateResponse,
  GraphStructure,
  SloStatusResponse,
  TestModelResponse,
} from "@/lib/types";
import { useAuth } from "./AuthProvider";
import { AdminLink, AdminNavContext, ConfigNumberField, RealTokensWarning, SavedWithConfigInfo, useAdminNav } from "./adminUi";
import { Collapsible, DataBar, InfoPopover, Popover, Tabs, type TabItem, type Tone } from "./primitives";
import { RemediationAdminSection, RemediationConfigCard, useRemediations } from "./RemediationAdminSection";
import { SloSection, useSloStatus } from "./SloSection";
import { TriageAdminSection } from "./TriageAdminSection";
import { LangGraphViewer, type TraceSelection, type TraceSource } from "./LangGraphViewer";
import { ErrorState, Skeleton, StatusDot } from "./ui";

type TestState = TestModelResponse | "pending";
type TestMap = Record<string, TestState>;

const DRY_RUN_POLL_MS = 3_000;
const FAULT_POLL_MS = 30_000;

/* ------------------------------------------------------------------ gate -- */
export function AdminPanel() {
  const { ready, configured, isAuthenticated, isAdmin, openSignIn, email } = useAuth();
  // Survives the gate switching to "Access restricted" after "Sign out everywhere".
  const [signedOutNotice, setSignedOutNotice] = useState<string | null>(null);

  if (!ready) {
    return (
      <>
        <AdminHead />
        <Skeleton height={260} />
      </>
    );
  }
  if (!isAuthenticated || !isAdmin) {
    return (
      <>
        <AdminHead />
        {signedOutNotice && !isAuthenticated && (
          <div className="notice notice-ok">
            <CircleCheck size={16} /> {signedOutNotice}
          </div>
        )}
        <section className="card state-box">
          <Lock size={28} />
          <h2 style={{ margin: 0 }}>Access restricted</h2>
          <p style={{ margin: 0, maxWidth: 480 }}>
            {isAuthenticated
              ? `${email ?? "This account"} is not a member of the Cognito "admin" group. Ask the project owner for access.`
              : "The admin panel is limited to members of the Cognito \"admin\" group. Sign in with an admin account to manage the AI analyst."}
          </p>
          {!isAuthenticated && configured && (
            <button type="button" className="btn btn-primary" onClick={openSignIn}>
              <Lock size={15} /> Sign in
            </button>
          )}
          {!configured && <span className="muted">Sign-in is not configured for this build.</span>}
          <Link href="/" className="link" style={{ fontSize: "0.85rem" }}>
            Back to the watchlist
          </Link>
        </section>
      </>
    );
  }
  return <AdminConsole onSignedOut={setSignedOutNotice} />;
}

/* ------------------------------------------------------ session security -- */
/**
 * "Sign out everywhere": Cognito GlobalSignOut with the admin's own access token
 * (no IAM permission). Revokes every refresh token of this user on every device,
 * this browser included. Only rendered for admins (the AdminPanel gate).
 */
function SessionSecuritySection({ onSignedOut }: { onSignedOut: (message: string) => void }) {
  const { signOutEverywhere } = useAuth();
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const run = async () => {
    setBusy(true);
    setError(null);
    try {
      const result = await signOutEverywhere();
      onSignedOut(
        result === "signed_out"
          ? "Signed out everywhere: every session of this account was revoked. Sign in again to continue."
          : "This session was already invalid, so it was removed from this browser. Sign in again to continue.",
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setBusy(false);
      setConfirming(false);
    }
  };

  return (
    <section className="card panel" id="sessions">
      <div className="panel-head">
        <h2 className="panel-title">
          <LogOut size={17} /> Sessions
          <InfoPopover label="About sign-in sessions" width={300}>
            <p>Sign-in lasts until sign-out on each browser.</p>
            <p>
              <em>Sign out everywhere</em> revokes the refresh tokens of this account on every browser and device,
              including this one. ID tokens already issued stay accepted by the API until they expire (at most 60
              minutes).
            </p>
          </InfoPopover>
        </h2>
      </div>
      {error && (
        <div className="notice notice-danger" style={{ marginBottom: "0.6rem" }}>
          <TriangleAlert size={16} /> {error}
        </div>
      )}
      {confirming ? (
        <div className="stack-fields">
          <div className="notice notice-warn" style={{ margin: 0 }}>
            <TriangleAlert size={16} />
            <span>
              Every device is signed out, this one included. ID tokens already issued stay valid for up to{" "}
              <strong>60 minutes</strong>.
            </span>
          </div>
          <span className="confirm-inline">
            Sign out of every device?
            <button type="button" className="btn btn-sm btn-danger" onClick={() => void run()} disabled={busy}>
              {busy ? <LoaderCircle size={13} className="spin" /> : <LogOut size={13} />} Confirm
            </button>
            <button type="button" className="btn btn-sm btn-ghost" onClick={() => setConfirming(false)} disabled={busy}>
              Cancel
            </button>
          </span>
        </div>
      ) : (
        <button type="button" className="btn btn-sm" onClick={() => setConfirming(true)}>
          <LogOut size={13} /> Sign out everywhere
        </button>
      )}
    </section>
  );
}

function AdminHead({ right }: { right?: React.ReactNode }) {
  return (
    <div className="page-head page-head-compact">
      <h1 className="page-title row" style={{ gap: "0.4rem" }}>
        AI control panel
        <InfoPopover label="About the AI control panel" width={320}>
          <p>
            Runtime model, prompts, optional nodes and caps of the analyst LangGraph: versioned, audited and reversible.
            Topology stays in Git.
          </p>
        </InfoPopover>
      </h1>
      {right}
    </div>
  );
}

/* --------------------------------------------------------------- console -- */
function AdminConsole({ onSignedOut }: { onSignedOut: (message: string) => void }) {
  const { getIdToken } = useAuth();
  const token = useCallback(async () => {
    const t = await getIdToken();
    if (!t) throw new ApiRequestError("Please sign in again.", 401);
    return t;
  }, [getIdToken]);

  const state = useAsync(async (signal) => adminApi.config(await token(), signal), "admin-config");
  const [tests, setTests] = useState<TestMap>({});

  const runTest = useCallback(
    async (modelId: string, effort: AnalystEffort | null) => {
      setTests((t) => ({ ...t, [modelId]: "pending" }));
      try {
        const result = await adminApi.testModel({ model_id: modelId, effort }, await token());
        setTests((t) => ({ ...t, [modelId]: result }));
      } catch (err) {
        const message = err instanceof Error ? err.message : String(err);
        setTests((t) => ({
          ...t,
          [modelId]: { model_id: modelId, effort, requires_use_case_form: false, ok: false, status: "error", message },
        }));
      }
    },
    [token],
  );

  const refresh = (
    <button type="button" className="btn btn-sm" onClick={() => state.reload(true)} disabled={state.loading}>
      <RefreshCw size={14} className={state.loading ? "spin" : undefined} /> Refresh
    </button>
  );

  if (state.error && !state.data) {
    const forbidden = state.error instanceof ApiRequestError && state.error.status === 403;
    return (
      <>
        <AdminHead right={refresh} />
        {forbidden ? (
          <section className="card state-box">
            <ShieldAlert size={28} color="var(--danger)" />
            <h2 style={{ margin: 0 }}>Admin group membership required</h2>
            <p style={{ margin: 0 }}>The API refused this account (403). Sign out and back in after being added to the group.</p>
          </section>
        ) : (
          <ErrorState error={state.error} onRetry={() => state.reload()} />
        )}
        <SessionSecuritySection onSignedOut={onSignedOut} />
      </>
    );
  }
  if (!state.data) {
    return (
      <>
        <AdminHead right={refresh} />
        <Skeleton height={90} />
        <Skeleton height={520} />
      </>
    );
  }
  const data = state.data;
  return (
    <>
      <AdminHead
        right={
          <span className="row">
            <span className="pill pill-mono" title={data.config.updated_at ?? undefined}>
              Active v{data.config.version} · {data.source === "dynamodb" ? "saved" : data.source === "builtin" ? "built-in default" : "fallback"}
            </span>
            {refresh}
          </span>
        }
      />
      {data.source === "fallback" && (
        <div className="notice notice-warn">
          <TriangleAlert size={16} /> The stored config is invalid (e.g. a model left the allowlist); the agent uses the built-in default.
        </div>
      )}
      {state.error && (
        <div className="notice notice-warn">
          <TriangleAlert size={16} /> Refresh failed: {state.error.message}
        </div>
      )}
      <AdminWorkspace
        key={`${data.config.version}:${data.config.updated_at ?? ""}`}
        data={data}
        tests={tests}
        runTest={runTest}
        token={token}
        reload={() => state.reload(true)}
        onSignedOut={onSignedOut}
      />
    </>
  );
}

/* ------------------------------------------------------------- workspace -- */
interface WorkspaceProps {
  data: AdminConfigResponse;
  tests: TestMap;
  runTest: (modelId: string, effort: AnalystEffort | null) => Promise<void>;
  token: () => Promise<string>;
  reload: () => void;
  onSignedOut: (message: string) => void;
}

interface SaveError {
  message: string;
  details: string[];
  conflict: boolean;
}

/**
 * Both graphs share ONE runtime config: the config editor, diff, versions and
 * "models used" work on the union of their nodes (runtime_config._flatten does
 * the same server-side), while the explorer shows one graph at a time.
 */
function mergeGraphs(filing: GraphStructure, transcript: GraphStructure | undefined): GraphStructure {
  if (!transcript) return filing;
  return {
    ...filing,
    nodes: [...filing.nodes, ...transcript.nodes],
    core_nodes: [...filing.core_nodes, ...transcript.core_nodes],
    optional_nodes: [...filing.optional_nodes, ...transcript.optional_nodes],
    llm_nodes: [...filing.llm_nodes, ...transcript.llm_nodes],
  };
}

function initialTab(): AdminTab {
  if (typeof window === "undefined") return "overview";
  return adminTargetFromUrl(window.location.search, window.location.hash)?.tab ?? "overview";
}

function scrollToAnchor(anchor: string) {
  // Tab ids themselves have no element: keep the scroll position.
  if ((ADMIN_TABS as string[]).includes(anchor)) return;
  document.getElementById(anchor)?.scrollIntoView({ behavior: "smooth", block: "start" });
}

const TAB_ITEMS: TabItem<AdminTab>[] = [
  { id: "overview", label: "Overview", icon: <LayoutDashboard size={15} aria-hidden="true" /> },
  { id: "analyst", label: "Analyst", icon: <BrainCircuit size={15} aria-hidden="true" /> },
  { id: "incidents", label: "Incidents & demos", icon: <Siren size={15} aria-hidden="true" /> },
  { id: "remediation", label: "Remediation", icon: <Wrench size={15} aria-hidden="true" /> },
  { id: "history", label: "History & security", icon: <History size={15} aria-hidden="true" /> },
];

function AdminWorkspace({ data: raw, tests, runTest, token, reload, onSignedOut }: WorkspaceProps) {
  const configGraph = useMemo(() => mergeGraphs(raw.graph, raw.transcript_graph), [raw.graph, raw.transcript_graph]);
  const data = useMemo(() => ({ ...raw, graph: configGraph }), [raw, configGraph]);
  const active = useMemo(() => editableOf(data.config), [data.config]);
  const [draft, setDraft] = useState<EditableAIConfig>(active);
  const changes = useMemo(() => diffConfigs(active, draft, data.graph), [active, draft, data.graph]);
  // Bumped on "Discard" so editors holding local text (prompts) re-read the draft.
  const [resetKey, setResetKey] = useState(0);

  /* ---- tabs + deep links ---- */
  const [tab, setTab] = useState<AdminTab>(initialTab);
  const selectTab = useCallback((next: AdminTab) => {
    setTab(next);
    const { pathname, search } = window.location;
    window.history.replaceState(window.history.state, "", `${pathname}${search}#${next}`);
  }, []);
  const go = useCallback((anchor: string) => {
    const next = tabForAnchor(anchor);
    if (!next) return;
    setTab(next);
    const { pathname, search } = window.location;
    window.history.replaceState(window.history.state, "", `${pathname}${search}#${anchor}`);
    window.setTimeout(() => scrollToAnchor(anchor), 80);
  }, []);

  useEffect(() => {
    const onHash = () => {
      const anchor = window.location.hash.slice(1);
      const next = tabForAnchor(anchor);
      if (!next) return;
      setTab(next);
      window.setTimeout(() => scrollToAnchor(anchor), 80);
    };
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  /* ---- shared fetches (KPI strip + tabs) ---- */
  const faults = useAsync(async (signal) => adminApi.faults(await token(), signal), "admin-faults");
  const { reload: reloadFaults } = faults;
  useEffect(() => {
    const id = window.setInterval(() => reloadFaults(true), FAULT_POLL_MS);
    return () => window.clearInterval(id);
  }, [reloadFaults]);
  const remediations = useRemediations(token);
  const slo = useSloStatus();

  /* ---- graphs + traces ---- */
  const triageGraph = raw.triage_graph ?? raw.graphs?.find((g) => g.kind === "triage");
  const [graphKind, setGraphKind] = useState<AnalysisKind>("filing");
  const shownGraph =
    graphKind === "transcript" && raw.transcript_graph
      ? raw.transcript_graph
      : graphKind === "triage" && triageGraph
        ? triageGraph
        : raw.graph;
  const shownRuns = useMemo(
    () => data.recent_runs.filter((r) => (r.kind ?? "filing") === graphKind),
    [data.recent_runs, graphKind],
  );

  const [selection, setSelection] = useState<TraceSelection>("");
  const [runCache, setRunCache] = useState<Record<string, AdminRun>>({});
  const [dryRun, setDryRun] = useState<DryRunView | null>(null);

  const selectTrace = useCallback(
    (value: TraceSelection) => {
      setSelection(value);
      if (!value.startsWith("run:")) return;
      const runId = value.slice(4);
      const known = data.recent_runs.find((r) => r.run_id === runId);
      if (known) setGraphKind(known.kind ?? "filing");
      // Recent runs already carry their trace; refetch for the latest state
      // (and to learn the kind of a deep-linked run that is not in the list).
      void token()
        .then((t) => adminApi.run(runId, t))
        .then((res) => {
          setRunCache((c) => ({ ...c, [runId]: res.run }));
          if (!known) setGraphKind(res.run.kind ?? "filing");
        })
        .catch(() => undefined);
    },
    [token, data.recent_runs],
  );

  // Deep links: /admin?run=<run_id> (e.g. from /incidents) highlights that
  // run's trace on its graph; #graph / #triage / #remediation pick the tab
  // (initialTab) and scroll once the data is loaded.
  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const runId = params.get("run");
    if (runId) selectTrace(`run:${runId}`);
    const target = adminTargetFromUrl(window.location.search, window.location.hash);
    if (target?.anchor) {
      const anchor = target.anchor;
      const id = window.setTimeout(() => scrollToAnchor(anchor), 120);
      return () => window.clearTimeout(id);
    }
    // Once per mount: later selections come from the UI.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const onTriageRunFinished = useCallback(
    (runId: string) => {
      reload();
      setGraphKind("triage");
      selectTrace(`run:${runId}`);
    },
    [reload, selectTrace],
  );

  const onTranscriptRunFinished = useCallback(
    (runId: string) => {
      reload();
      selectTrace(`run:${runId}`);
    },
    [reload, selectTrace],
  );

  const switchGraph = (kind: AnalysisKind) => {
    setGraphKind(kind);
    setSelection((current) => (current === "dry-run" && kind === "filing" ? current : ""));
  };

  const traceSource = useMemo<TraceSource | null>(() => {
    if (selection === "dry-run") {
      return dryRun ? { label: `the dry run on ${dryRun.ticker ?? "?"} (${dryRun.status.toLowerCase()})`, trace: dryRun.trace, dryRun: true } : null;
    }
    if (selection.startsWith("run:")) {
      const id = selection.slice(4);
      const run = runCache[id] ?? data.recent_runs.find((r) => r.run_id === id);
      if (!run) return null;
      return {
        label: `${run.dry_run ? "dry run" : run.kind === "triage" ? "triage run" : "run"} ${run.ticker ?? ""} · ${run.status ?? ""} · ${formatDateTime(run.started_at)}`,
        trace: run.trace ?? [],
        dryRun: run.dry_run,
      };
    }
    return null;
  }, [selection, dryRun, runCache, data.recent_runs]);

  /* ---- validation + save ---- */
  const capsInvalid =
    CAP_FIELDS.some(({ name }) => {
      const v = draft[name];
      const { min, max } = data.bounds[name];
      return !Number.isInteger(v) || v < min || v > max;
    }) ||
    costErrors(draft, data.bounds).length > 0 ||
    remediationErrors(draft, data.bounds, data.remediation_models).length > 0;
  const used = modelsUsed(draft, data.graph);
  const blocked = used.filter((m) => {
    const t = tests[m];
    return t !== undefined && t !== "pending" && t.status === "not_available_for_account";
  });

  const [note, setNote] = useState("");
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<SaveError | null>(null);
  const canSave = changes.length > 0 && !capsInvalid && blocked.length === 0 && !saving;

  const save = async () => {
    setSaving(true);
    setSaveError(null);
    try {
      // toSaveRequest serializes EVERY editable field (remediation settings included).
      await adminApi.saveConfig(toSaveRequest(draft, data.config.version, note), await token());
      reload();
    } catch (err) {
      const e = err instanceof ApiRequestError ? err : null;
      setSaveError({
        message: err instanceof Error ? err.message : String(err),
        details: e?.details ?? [],
        conflict: e?.status === 409,
      });
      setSaving(false);
    }
  };

  const discard = () => {
    setDraft(active);
    setSaveError(null);
    setResetKey((k) => k + 1);
  };

  const saveProps: SaveProps = {
    note,
    setNote,
    saving,
    error: saveError,
    canSave,
    onSave: () => void save(),
    onDiscard: discard,
  };

  const renderPanel = (id: AdminTab) => {
    switch (id) {
      case "overview":
        return (
          <>
            <BudgetBanner spend={data.spend} />
            <div className="grid-2 admin-pair" style={{ marginTop: 0 }}>
              <SpendCard spend={data.spend} />
              <RecentRunsTable
                runs={data.recent_runs}
                onPick={(s) => {
                  selectTrace(s);
                  go("graph");
                }}
              />
            </div>
            <SloSection compact state={slo} />
          </>
        );
      case "analyst":
        return (
          <>
            <ModelSection data={data} draft={draft} setDraft={setDraft} tests={tests} runTest={runTest} />
            <CostControls data={data} draft={draft} setDraft={setDraft} />
            <section className="card panel" id="graph">
              <div className="panel-head">
                <h2 className="panel-title">
                  <Workflow size={17} /> LangGraph explorer &amp; config editor
                  <GraphInfo kind={graphKind} triageCap={data.config.max_triage_runs_per_day} />
                </h2>
                <div className="row wrap" style={{ gap: "0.6rem" }}>
                  <div className="segmented" role="group" aria-label="Graph">
                    <button type="button" aria-pressed={graphKind === "filing"} onClick={() => switchGraph("filing")}>
                      Filing analyst
                    </button>
                    <button
                      type="button"
                      aria-pressed={graphKind === "transcript"}
                      disabled={!raw.transcript_graph}
                      onClick={() => switchGraph("transcript")}
                    >
                      Earnings calls
                    </button>
                    <button type="button" aria-pressed={graphKind === "triage"} disabled={!triageGraph} onClick={() => switchGraph("triage")}>
                      Incident triage
                    </button>
                  </div>
                  <span className="muted num" style={{ fontSize: "0.78rem" }}>
                    {shownGraph.nodes.length} nodes · {shownGraph.edges.length} edges
                  </span>
                </div>
              </div>
              <LangGraphViewer
                key={`${graphKind}:${resetKey}`}
                graph={shownGraph}
                catalog={data.catalog}
                bounds={data.bounds}
                limits={data.limits}
                draft={draft}
                active={active}
                onChange={setDraft}
                runs={shownRuns}
                selection={selection}
                onSelect={selectTrace}
                source={traceSource}
                dryRunAvailable={dryRun !== null && graphKind === "filing"}
              />
              <div className="grid-2 admin-pair">
                <DraftPanel
                  data={data}
                  changes={changes}
                  blocked={blocked}
                  tests={tests}
                  used={used}
                  reload={reload}
                  {...saveProps}
                />
                {graphKind === "triage" ? (
                  <div className="card panel" style={{ background: "rgba(5,6,12,0.35)" }}>
                    <div className="panel-head">
                      <h3 className="panel-title" style={{ fontSize: "0.95rem" }}>
                        <Siren size={15} /> Incident triage runs
                        <InfoPopover label="How triage runs start" width={280}>
                          <p>
                            Triage runs start automatically when a project alarm enters ALARM (EventBridge → Step
                            Functions). Finished runs appear in the trace selector.
                          </p>
                        </InfoPopover>
                      </h3>
                    </div>
                    <p className="muted" style={{ fontSize: "0.82rem", margin: 0 }}>
                      Start one manually or inject a demo fault in{" "}
                      <AdminLink anchor="triage">Incidents &amp; demos</AdminLink>.
                    </p>
                    <Link href="/incidents" className="btn btn-sm" style={{ marginTop: "0.7rem" }}>
                      <Siren size={13} /> Open /incidents
                    </Link>
                  </div>
                ) : graphKind === "transcript" ? (
                  <TranscriptAnalyzePanel
                    available={raw.transcript_analysis_available}
                    token={token}
                    onFinished={onTranscriptRunFinished}
                  />
                ) : (
                  <DryRunPanel
                    data={data}
                    draft={draft}
                    disabledReason={
                      capsInvalid
                        ? "Fix the caps first."
                        : blocked.length > 0
                          ? "The draft uses a model that is not available for this account."
                          : !data.dry_run_available
                            ? "Dry runs are not configured on this deployment."
                            : null
                    }
                    dryRun={dryRun}
                    setDryRun={setDryRun}
                    onStarted={() => setSelection("dry-run")}
                    token={token}
                  />
                )}
              </div>
            </section>
          </>
        );
      case "incidents":
        return <TriageAdminSection token={token} faults={faults} spendState={data.spend.state} onRunFinished={onTriageRunFinished} />;
      case "remediation":
        return (
          <>
            <RemediationAdminSection token={token} state={remediations} />
            <RemediationConfigCard data={data} draft={draft} setDraft={setDraft} />
          </>
        );
      case "history":
        return (
          <>
            <VersionsSection data={data} active={active} token={token} reload={reload} />
            <SessionSecuritySection onSignedOut={onSignedOut} />
          </>
        );
    }
  };

  return (
    <AdminNavContext.Provider value={go}>
      <AdminKpiStrip data={data} faults={faults.data} remediations={remediations.data} slo={slo.data} />
      <Tabs
        label="Admin sections"
        tabs={TAB_ITEMS}
        value={tab}
        onChange={selectTab}
        renderPanel={renderPanel}
        keepMounted
        className="admin-tabs"
      />
      {changes.length > 0 && (
        <UnsavedBar data={data} changes={changes} blocked={blocked} capsInvalid={capsInvalid} {...saveProps} />
      )}
    </AdminNavContext.Provider>
  );
}

function GraphInfo({ kind, triageCap }: { kind: AnalysisKind; triageCap: number }) {
  return (
    <InfoPopover label="About this graph" width={320}>
      {kind === "triage" ? (
        <p>
          CloudWatch alarm → incident report with seven read-only diagnostic tools. It uses the default model and the
          global token caps; its prompts are built in. Daily cap: {triageCap} triage runs (cost controls). Pick a triage
          run in the trace selector to overlay its per-node trace.
        </p>
      ) : kind === "transcript" ? (
        <p>
          Same runtime config as the filing analyst (default model, caps); the two LLM nodes take their own prompt and
          model overrides. Long calls are chunked by speaker turns (map) and merged (reduce).
        </p>
      ) : (
        <p>Click a node to inspect its trace and edit its runtime settings; pick a run to overlay its executed path.</p>
      )}
      <p>Topology comes from graph_spec.py (read-only here; changes go through Git).</p>
    </InfoPopover>
  );
}

/* ------------------------------------------------------------ KPI strip -- */
function spendTone(state: AdminConfigResponse["spend"]["state"]): Tone {
  return state === "hard_stop" ? "danger" : state === "warning" ? "warn" : "ok";
}

function AdminKpiStrip({
  data,
  faults,
  remediations,
  slo,
}: {
  data: AdminConfigResponse;
  faults: FaultStateResponse | null;
  remediations: AdminRemediationsResponse | null;
  slo: SloStatusResponse | null;
}) {
  const go = useAdminNav();
  const now = useNow(1_000);
  const { spend, config, catalog } = data;
  const model = catalog.models.find((m) => m.model_id === config.default_model_id);
  const pct = spend.hard_stop_usd > 0 ? (spend.month_to_date_usd / spend.hard_stop_usd) * 100 : 0;
  const summary = sloSummary(slo);
  const remaining = faults?.active ? remainingSeconds(faults.expires_at, faults.remaining_seconds, now, now) : 0;
  const faultActive = Boolean(faults?.active) && remaining > 0;
  const usage = remediations?.usage;

  return (
    <section className="admin-kpis" aria-label="Admin summary">
      <button type="button" className="card admin-kpi" onClick={() => go?.("models")}>
        <span className="kpi-label">Active model</span>
        <span className="admin-kpi-value" title={config.default_model_id}>
          {model?.name ?? friendlyModelName(config.default_model_id)}
        </span>
        <span className="row" style={{ gap: "0.3rem" }}>
          {model?.supports_effort ? (
            <span className="pill pill-violet">{config.default_effort} effort</span>
          ) : (
            <span className="pill">no effort setting</span>
          )}
        </span>
      </button>

      <button type="button" className="card admin-kpi" onClick={() => go?.("spend")}>
        <span className="kpi-label">AI spend MTD</span>
        <span className="admin-kpi-value num">
          {formatCostUsd(spend.month_to_date_usd)}
          <span className="muted"> / {formatCostUsd(spend.hard_stop_usd)}</span>
        </span>
        <DataBar
          value={Math.max(pct, spend.month_to_date_usd > 0 ? 1 : 0)}
          tone={spendTone(spend.state)}
          title={`${pct.toFixed(1)}% of the monthly AI hard stop`}
        />
        <span className={`admin-kpi-foot ${spend.state === "ok" ? "muted" : spend.state === "warning" ? "text-warn" : "text-danger"}`}>
          {spend.state === "hard_stop" ? "Hard stop reached" : spend.state === "warning" ? "Over the warning" : "Within budget"}
        </span>
      </button>

      <button type="button" className="card admin-kpi" onClick={() => go?.("slo")}>
        <span className="kpi-label">SLOs</span>
        <span className="admin-kpi-value row" style={{ gap: "0.45rem" }}>
          <StatusDot status={summary.tone} title={summary.text} />
          {!slo ? "…" : summary.tone === "ok" ? "OK" : summary.tone === "danger" ? "At risk" : "No data"}
        </span>
        <span className="admin-kpi-foot muted">{slo ? summary.text : "Loading…"}</span>
      </button>

      {faultActive && faults ? (
        <button type="button" className="card admin-kpi admin-kpi-danger" onClick={() => go?.("faults")}>
          <span className="kpi-label">Active fault</span>
          <span className="admin-kpi-value">
            <span className="pill pill-danger">{faultModeLabel(faults.mode)}</span>
          </span>
          <span className="admin-kpi-foot text-danger num">{formatCountdown(remaining)} left</span>
        </button>
      ) : (
        <button type="button" className="card admin-kpi" onClick={() => go?.("remediation")}>
          <span className="kpi-label">Remediations this month</span>
          <span className="admin-kpi-value num">
            {usage ? usage.count : "—"}
            {usage && <span className="muted"> / {usage.cap}</span>}
          </span>
          {usage && (
            <DataBar
              value={usage.cap > 0 ? (usage.count / usage.cap) * 100 : 0}
              tone={usage.count >= usage.cap ? "danger" : "violet"}
            />
          )}
          <span className="admin-kpi-foot muted">No fault active</span>
        </button>
      )}
    </section>
  );
}

/* ----------------------------------------------------------- unsaved bar -- */
interface SaveProps {
  note: string;
  setNote: (note: string) => void;
  saving: boolean;
  error: SaveError | null;
  canSave: boolean;
  onSave: () => void;
  onDiscard: () => void;
}

function UnsavedBar({
  data,
  changes,
  blocked,
  capsInvalid,
  note,
  setNote,
  saving,
  error,
  canSave,
  onSave,
  onDiscard,
}: SaveProps & {
  data: AdminConfigResponse;
  changes: ConfigChange[];
  blocked: string[];
  capsInvalid: boolean;
}) {
  const go = useAdminNav();
  const reason =
    blocked.length > 0
      ? `Blocked: ${blocked.map(friendlyModelName).join(", ")} not available for this account`
      : capsInvalid
        ? "Fix the invalid fields first"
        : null;
  return (
    <div className="unsaved-bar" role="region" aria-label="Unsaved changes">
      <span className="unsaved-count">
        <span className="dot dot-warn" aria-hidden="true" />
        <strong className="num">{changes.length}</strong> unsaved change{changes.length === 1 ? "" : "s"}
      </span>
      {reason && (
        <span className="text-danger unsaved-reason" role="status">
          <Ban size={13} aria-hidden="true" /> {reason}
        </span>
      )}
      {!reason && error && (
        <span className="text-danger unsaved-reason" role="status">
          <TriangleAlert size={13} aria-hidden="true" /> Save failed: {error.message}
        </span>
      )}
      <span className="spacer" />
      <Popover
        label="Review the unsaved changes"
        trigger={
          <>
            <GitCompare size={13} aria-hidden="true" /> Review
          </>
        }
        title={`Draft vs active (v${data.config.version})`}
        align="end"
        width={440}
        className="unsaved-review"
      >
        <div className="unsaved-diff">
          <DiffList changes={changes} graph={data.graph} empty="No changes" />
        </div>
        <NoteField note={note} setNote={setNote} max={data.limits.note_max_chars} />
        <button type="button" className="btn btn-sm btn-ghost" style={{ alignSelf: "flex-start" }} onClick={() => go?.("draft")}>
          <GitCompare size={13} /> Open the draft panel
        </button>
      </Popover>
      <button type="button" className="btn btn-sm btn-ghost" disabled={saving} onClick={onDiscard}>
        Discard
      </button>
      <button type="button" className="btn btn-primary btn-sm" disabled={!canSave} onClick={onSave} title={reason ?? undefined}>
        {saving ? <LoaderCircle size={14} className="spin" /> : <Save size={14} />} Save as v{data.config.version + 1}
      </button>
    </div>
  );
}

function NoteField({ note, setNote, max }: { note: string; setNote: (n: string) => void; max: number }) {
  return (
    <label className="field">
      <span className="row" style={{ justifyContent: "space-between" }}>
        <span className="field-label">Change note</span>
        <span className="muted num" style={{ fontSize: "0.72rem" }}>
          {note.length} / {max}
        </span>
      </span>
      <input
        className="input"
        value={note}
        maxLength={max}
        placeholder="Why this change? (shown in the audit log)"
        onChange={(e) => setNote(e.target.value)}
      />
    </label>
  );
}

/* ------------------------------------------------------- model section -- */
function testBadge(model: CatalogModel, t: TestState | undefined) {
  if (t === "pending") {
    return (
      <span className="pill">
        <LoaderCircle size={12} className="spin" /> Testing…
      </span>
    );
  }
  if (!t) {
    return model.requires_use_case_form ? <span className="pill">Use-case form</span> : <span className="pill">No form needed</span>;
  }
  switch (t.status) {
    case "accessible":
      return (
        <span className="pill pill-ok" title={t.reply ? `Reply: ${t.reply}` : undefined}>
          <CircleCheck size={12} /> Accessible · {formatCount(t.latency_ms ?? null)} ms
        </span>
      );
    case "access_not_enabled":
      return (
        <span className="pill pill-warn" title={t.message}>
          <TriangleAlert size={12} /> Access not enabled{model.requires_use_case_form ? " — Bedrock use-case form required" : ""}
        </span>
      );
    case "not_available_for_account":
      return (
        <span className="pill pill-danger" title={t.message}>
          <Ban size={12} /> Not available for this account
        </span>
      );
    default:
      return (
        <span className="pill pill-danger" title={t.message}>
          <TriangleAlert size={12} /> Test failed
        </span>
      );
  }
}

function ModelSection({
  data,
  draft,
  setDraft,
  tests,
  runTest,
}: {
  data: AdminConfigResponse;
  draft: EditableAIConfig;
  setDraft: (d: EditableAIConfig) => void;
  tests: TestMap;
  runTest: (modelId: string, effort: AnalystEffort | null) => Promise<void>;
}) {
  const { catalog, spend } = data;
  const selected = catalog.models.find((m) => m.model_id === draft.default_model_id) ?? catalog.models[0];
  const baseline = catalog.models.find((m) => m.model_id === catalog.default_model_id);
  const selectedTest = selected ? tests[selected.model_id] : undefined;
  const maxCost = Math.max(0, ...catalog.models.map((m) => m.typical_run_cost_usd));

  return (
    <section className="card panel" id="models">
      <div className="panel-head">
        <h2 className="panel-title">
          <SlidersHorizontal size={17} /> Default model
          <InfoPopover label="About the model catalog" width={300}>
            <p>
              {catalog.models.length} allowlisted Bedrock inference profiles. Prices are per 1M tokens; a typical analysis
              is ≈{formatCount(catalog.typical_run_tokens.input)} input + {formatCount(catalog.typical_run_tokens.output)}{" "}
              output tokens. The bars compare that typical cost with the most expensive model.
            </p>
          </InfoPopover>
        </h2>
      </div>

      <div className="model-grid" role="radiogroup" aria-label="Default model">
        {catalog.models.map((m) => {
          const isSelected = m.model_id === draft.default_model_id;
          const t = tests[m.model_id];
          const unavailable = t !== undefined && t !== "pending" && t.status === "not_available_for_account";
          const share = maxCost > 0 ? (m.typical_run_cost_usd / maxCost) * 100 : null;
          return (
            <div key={m.model_id} className={`model-card${isSelected ? " selected" : ""}${unavailable ? " unavailable" : ""}`}>
              <button
                type="button"
                role="radio"
                aria-checked={isSelected}
                className="model-pick"
                onClick={() => setDraft({ ...draft, default_model_id: m.model_id })}
                title={unavailable ? `${m.name} is not available for this account` : undefined}
              >
                <span className="row" style={{ justifyContent: "space-between", width: "100%" }}>
                  <strong>{m.name}</strong>
                  <span className="row" style={{ gap: "0.3rem" }}>
                    {m.model_id === data.config.default_model_id && <span className="pill pill-info">Active</span>}
                    {m.model_id === catalog.default_model_id && <span className="pill">Default</span>}
                  </span>
                </span>
                <span className="model-prices num">
                  <span>
                    ${m.input_per_million_usd} <em>in</em>
                  </span>
                  <span>
                    ${m.output_per_million_usd} <em>out</em>
                  </span>
                  {m.supports_effort && <span className="pill pill-violet">Effort</span>}
                </span>
                <DataBar
                  className="model-cost"
                  value={share}
                  tone={unavailable ? "neutral" : m.budget_warning ? "warn" : "ok"}
                  label="Typical analysis"
                  display={`≈${formatCostUsd(m.typical_run_cost_usd)}`}
                  title={share === null ? undefined : `${Math.round(share)}% of the most expensive model`}
                />
              </button>
              <div className="model-test row">
                {testBadge(m, t)}
                <span className="row" style={{ gap: "0.15rem" }}>
                  <InfoPopover label={`${m.name} model ID`} align="end" width={280}>
                    <p className="mono" style={{ overflowWrap: "anywhere", color: "var(--text)" }}>
                      {m.model_id}
                    </p>
                    {m.budget_warning && <p className="text-warn">Higher cost than the default.</p>}
                  </InfoPopover>
                  <button
                    type="button"
                    className="btn btn-sm btn-ghost"
                    disabled={t === "pending"}
                    onClick={() => void runTest(m.model_id, m.supports_effort ? draft.default_effort : null)}
                    title="16-token Bedrock Converse call"
                  >
                    <FlaskConical size={13} /> Test
                  </button>
                </span>
              </div>
            </div>
          );
        })}
      </div>

      {selected && (
        <div className="selected-model">
          <div className="row" style={{ flexWrap: "wrap", gap: "0.75rem" }}>
            <span>
              Draft default: <strong>{selected.name}</strong>
            </span>
            {selected.supports_effort ? (
              <span className="row" style={{ gap: "0.45rem" }}>
                <span className="muted" style={{ fontSize: "0.82rem" }}>
                  Effort
                </span>
                <span className="segmented" role="group" aria-label="Adaptive-thinking effort">
                  {catalog.efforts.map((eff) => (
                    <button
                      key={eff}
                      type="button"
                      aria-pressed={draft.default_effort === eff}
                      onClick={() => setDraft({ ...draft, default_effort: eff })}
                    >
                      {eff}
                    </button>
                  ))}
                </span>
              </span>
            ) : (
              <span className="muted" style={{ fontSize: "0.78rem" }}>
                No adaptive-thinking effort setting
              </span>
            )}
            <span className="spacer" />
            {testBadge(selected, selectedTest)}
            <button
              type="button"
              className="btn btn-sm"
              disabled={selectedTest === "pending"}
              onClick={() => void runTest(selected.model_id, selected.supports_effort ? draft.default_effort : null)}
            >
              <FlaskConical size={14} /> Test model
            </button>
          </div>

          {selectedTest && selectedTest !== "pending" && selectedTest.status === "not_available_for_account" && (
            <div className="notice notice-danger">
              <Ban size={16} />
              <span>
                <strong>Not available for this account on Amazon Bedrock.</strong> This is an account-level restriction
                (no form unlocks it). Saving is blocked while the draft uses this model, so the live agent cannot break.
              </span>
            </div>
          )}
          {selectedTest && selectedTest !== "pending" && selectedTest.status === "access_not_enabled" && (
            <div className="notice notice-warn">
              <TriangleAlert size={16} />
              <span>{selectedTest.message ?? "Access not enabled for this model."} Analyses on it would fail until access is granted.</span>
            </div>
          )}
          {selected.budget_warning && (
            <div className="notice notice-warn">
              <Coins size={16} />
              <span>
                <strong>Budget warning:</strong> ≈{formatCostUsd(selected.typical_run_cost_usd)} per analysis
                {baseline && baseline.typical_run_cost_usd > 0
                  ? ` (${Math.round(selected.typical_run_cost_usd / baseline.typical_run_cost_usd)}× ${baseline.name})`
                  : ""}
                . The {formatCostUsd(spend.hard_stop_usd)} monthly hard stop and the per-run token cap still apply.
              </span>
            </div>
          )}
        </div>
      )}
    </section>
  );
}

/* ----------------------------------------------------------------- spend -- */
function BudgetBanner({ spend }: { spend: AdminConfigResponse["spend"] }) {
  if (spend.state === "ok") return null;
  const hard = spend.state === "hard_stop";
  const alertAt = hard ? spend.hard_stop_alert_sent_at : spend.warning_alert_sent_at;
  return (
    <div className={`notice ${hard ? "notice-danger" : "notice-warn"}`} role="status" style={{ margin: 0 }}>
      <TriangleAlert size={16} />
      <span>
        {hard ? (
          <>
            <strong>Monthly AI hard stop reached:</strong> {formatCostUsd(spend.month_to_date_usd)} of{" "}
            {formatCostUsd(spend.hard_stop_usd)}. Automatic analyses (new filings and earnings calls) are skipped until
            next month. “Analyze now” can override it per run (tick the override box); dry runs also spend beyond it.
          </>
        ) : (
          <>
            <strong>AI spend warning:</strong> {formatCostUsd(spend.month_to_date_usd)} this month, warning at{" "}
            {formatCostUsd(spend.warning_usd)}. Automatic analyses continue until the {formatCostUsd(spend.hard_stop_usd)}{" "}
            hard stop.
          </>
        )}
        {alertAt ? ` Alert e-mailed ${formatRelative(alertAt)}.` : ""}
      </span>
    </div>
  );
}

function SpendCard({ spend }: { spend: AdminConfigResponse["spend"] }) {
  const pct = spend.hard_stop_usd > 0 ? Math.min(100, (spend.month_to_date_usd / spend.hard_stop_usd) * 100) : 0;
  const warnPct = spend.hard_stop_usd > 0 ? Math.min(100, (spend.warning_usd / spend.hard_stop_usd) * 100) : 0;
  return (
    <div className="card tele-card spend-card" id="spend">
      <span className="tele-head">
        <Coins size={15} /> AI spend · {spend.month} (UTC)
      </span>
      <span className="tele-value">
        {formatCostUsd(spend.month_to_date_usd)}
        <span className="muted" style={{ fontSize: "1rem" }}>
          {" "}
          / {formatCostUsd(spend.hard_stop_usd)} hard stop
        </span>
      </span>
      <div className="spend-bar">
        <DataBar
          value={Math.max(pct, spend.month_to_date_usd > 0 ? 1 : 0)}
          tone={spendTone(spend.state)}
          thickness={6}
          title={`${pct.toFixed(1)}% of the monthly AI hard stop`}
        />
        <span className="spend-bar-mark" aria-hidden="true" style={{ left: `${warnPct}%` }} title={`Warning at ${formatCostUsd(spend.warning_usd)}`} />
      </div>
      <dl className="kv-strip">
        <div>
          <dt>Warning at</dt>
          <dd className="num">{formatCostUsd(spend.warning_usd)}</dd>
        </div>
        <div>
          <dt>Billable runs</dt>
          <dd className="num">{spend.run_count_mtd}</dd>
        </div>
        <div>
          <dt>Analyses today</dt>
          <dd className="num">
            {spend.analyses_today} / {spend.daily_safety_limit}
          </dd>
        </div>
        <div>
          <dt>Last {spend.recent_run_count} runs</dt>
          <dd className="num">{formatCostUsd(spend.recent_runs_cost_usd)}</dd>
        </div>
      </dl>
      <Collapsible title="Ledger details" size="sm">
        <ul className="ledger-notes">
          <li>Billable runs include retries, dry runs and model tests.</li>
          {spend.seed_usd > 0 && <li>{formatCostUsd(spend.seed_usd)} comes from runs before the ledger existed.</li>}
          {spend.truncated && <li>The seed is partial (large month).</li>}
          <li>The analyses-today count is the daily safety limit ({spend.daily_safety_limit} per UTC day).</li>
          <li>The AWS Budget of ${spend.budget_limit_usd.toFixed(2)} is account-wide (all services).</li>
        </ul>
      </Collapsible>
    </div>
  );
}

/** Monthly AI spend thresholds and the daily safety limit (part of the versioned runtime config). */
function CostControls({
  data,
  draft,
  setDraft,
}: {
  data: AdminConfigResponse;
  draft: EditableAIConfig;
  setDraft: (d: EditableAIConfig) => void;
}) {
  const errors = costErrors(draft, data.bounds);
  return (
    <section className="card panel" aria-label="Cost controls" id="cost-controls">
      <div className="panel-head" style={{ marginBottom: "0.6rem" }}>
        <h3 className="panel-title">
          <ShieldAlert size={16} /> Cost controls
        </h3>
        <span className="row" style={{ gap: "0.35rem" }}>
          <span className="pill pill-mono">UTC month</span>
          <SavedWithConfigInfo />
        </span>
      </div>
      <div className="caps-grid">
        {COST_FIELDS.map(({ name, label, hint, usd }) => {
          const { min, max } = data.bounds[name];
          return (
            <ConfigNumberField
              key={name}
              label={label}
              hint={hint}
              min={min}
              max={max}
              step={usd ? 0.01 : 1}
              integer={!usd}
              value={draft[name]}
              changed={draft[name] !== data.config[name]}
              onChange={(v) => setDraft({ ...draft, [name]: v })}
            />
          );
        })}
      </div>
      {errors.length > 0 && (
        <p className="text-danger" role="alert" style={{ fontSize: "0.78rem", margin: "0.45rem 0 0" }}>
          {errors.join(" · ")}
        </p>
      )}
    </section>
  );
}

function runPill(status: string | null) {
  const tone =
    status === "SUCCEEDED" || status === "DRY_RUN"
      ? "pill-ok"
      : status === "FAILED" || status === "DRY_RUN_FAILED"
        ? "pill-danger"
        : "pill-warn";
  return <span className={`pill ${tone}`}>{status ?? "?"}</span>;
}

function RecentRunsTable({ runs, onPick }: { runs: AdminRun[]; onPick: (s: TraceSelection) => void }) {
  const now = useNow();
  return (
    <div className="card" style={{ padding: "0.9rem 1rem" }} id="runs">
      <div className="panel-head" style={{ marginBottom: "0.5rem" }}>
        <h3 className="panel-title" style={{ fontSize: "0.92rem" }}>
          <Zap size={15} /> Recent runs · measured cost
        </h3>
      </div>
      {runs.length === 0 ? (
        <div className="chart-empty" style={{ height: 80 }}>
          No agent runs yet
        </div>
      ) : (
        <div className="table-wrap" style={{ maxHeight: 290 }}>
          <table className="data-table">
            <thead>
              <tr>
                <th className="left">Run</th>
                <th className="left">Model</th>
                <th>Tokens</th>
                <th>Cost</th>
                <th aria-label="Trace" />
              </tr>
            </thead>
            <tbody>
              {runs.map((r) => (
                <tr key={r.run_id}>
                  <td className="left text">
                    <span className="row" style={{ gap: "0.35rem" }}>
                      <strong>{r.kind === "triage" ? "Triage" : (r.ticker ?? "—")}</strong>
                      {runPill(r.status)}
                      {r.kind === "transcript" && (
                        <span className="pill pill-violet" title="Earnings call review">
                          Call {r.quarter ?? ""}
                        </span>
                      )}
                    </span>
                    <span className="muted" style={{ fontSize: "0.72rem" }} title={formatDateTime(r.started_at)}>
                      {formatRelative(r.started_at, now)}
                      {r.config_version !== null && r.config_version !== undefined ? ` · config v${r.config_version}` : ""}
                    </span>
                  </td>
                  <td className="left text" title={r.model_id ?? undefined} style={{ fontSize: "0.8rem" }}>
                    {friendlyModelName(r.model_id)}
                    {r.effort ? ` · ${r.effort}` : ""}
                  </td>
                  <td>{r.input_tokens !== null || r.output_tokens !== null ? formatCount((r.input_tokens ?? 0) + (r.output_tokens ?? 0)) : "—"}</td>
                  <td>{formatCostUsd(r.estimated_cost_usd)}</td>
                  <td>
                    <button
                      type="button"
                      className="btn btn-sm btn-ghost"
                      onClick={() => onPick(`run:${r.run_id}`)}
                      title="Highlight this run on the graph"
                      aria-label={`Highlight run ${r.ticker ?? r.run_id} on the graph`}
                    >
                      <Workflow size={13} />
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

/* ------------------------------------------------------------ diff/save -- */
function DiffList({ changes, graph, empty }: { changes: ConfigChange[]; graph: GraphStructure; empty: string }) {
  if (changes.length === 0) {
    return (
      <div className="chart-empty" style={{ height: 64 }}>
        {empty}
      </div>
    );
  }
  return (
    <ul className="diff-list">
      {changes.map((c) => (
        <li key={c.field}>
          <span className="diff-field">{fieldLabel(c.field, graph)}</span>
          <span className="diff-old" title={typeof c.old === "string" ? c.old : undefined}>
            {c.field.endsWith("model_id") && typeof c.old === "string" ? friendlyModelName(c.old) : displayValue(c.old, c.field)}
          </span>
          <span className="diff-arrow" aria-hidden="true">
            →
          </span>
          <span className="diff-new" title={typeof c.new === "string" ? c.new : undefined}>
            {c.field.endsWith("model_id") && typeof c.new === "string" ? friendlyModelName(c.new) : displayValue(c.new, c.field)}
          </span>
        </li>
      ))}
    </ul>
  );
}

function DraftPanel({
  data,
  changes,
  blocked,
  tests,
  used,
  reload,
  note,
  setNote,
  saving,
  error,
  canSave,
  onSave,
  onDiscard,
}: SaveProps & {
  data: AdminConfigResponse;
  changes: ConfigChange[];
  blocked: string[];
  tests: TestMap;
  used: string[];
  reload: () => void;
}) {
  const untested = used.filter((m) => {
    const info = data.catalog.models.find((x) => x.model_id === m);
    return info?.requires_use_case_form && tests[m] === undefined && m !== data.config.default_model_id;
  });

  return (
    <div className="card panel" style={{ background: "rgba(5,6,12,0.35)" }} id="draft">
      <div className="panel-head">
        <h3 className="panel-title" style={{ fontSize: "0.95rem" }}>
          <GitCompare size={15} /> Draft vs active (v{data.config.version})
          <InfoPopover label="How saving works" width={280}>
            <p>The next analysis picks up the new version; nothing is redeployed. Every version can be rolled back.</p>
          </InfoPopover>
        </h3>
        {changes.length > 0 && (
          <span className="pill pill-warn">
            {changes.length} change{changes.length === 1 ? "" : "s"}
          </span>
        )}
      </div>
      <DiffList changes={changes} graph={data.graph} empty="No changes: edit the model, nodes, prompts or caps." />

      {blocked.length > 0 && (
        <div className="notice notice-danger" style={{ marginTop: "0.7rem" }}>
          <Ban size={16} />
          <span>
            Saving blocked: {blocked.map(friendlyModelName).join(", ")} {blocked.length === 1 ? "is" : "are"} not available for
            this account on Amazon Bedrock.
          </span>
        </div>
      )}
      {untested.length > 0 && blocked.length === 0 && (
        <div className="notice notice-info" style={{ marginTop: "0.7rem" }}>
          <FlaskConical size={16} />
          <span>Test {untested.map(friendlyModelName).join(", ")} before saving to confirm Bedrock access.</span>
        </div>
      )}

      <div style={{ marginTop: "0.8rem" }}>
        <NoteField note={note} setNote={setNote} max={data.limits.note_max_chars} />
      </div>

      {error && (
        <div className="notice notice-danger" style={{ marginTop: "0.7rem" }}>
          <TriangleAlert size={16} />
          <span>
            {error.message}
            {error.details.length > 0 && (
              <ul style={{ margin: "0.3rem 0 0", paddingLeft: "1.1rem" }}>
                {error.details.map((d) => (
                  <li key={d}>{d}</li>
                ))}
              </ul>
            )}
            {error.conflict && (
              <button type="button" className="btn btn-sm" style={{ marginTop: "0.4rem" }} onClick={reload}>
                <RefreshCw size={13} /> Reload active config
              </button>
            )}
          </span>
        </div>
      )}

      <div className="row" style={{ justifyContent: "flex-end", marginTop: "0.8rem" }}>
        <button type="button" className="btn btn-sm btn-ghost" disabled={changes.length === 0 || saving} onClick={onDiscard}>
          Discard
        </button>
        <button type="button" className="btn btn-primary btn-sm" disabled={!canSave} onClick={onSave}>
          {saving ? <LoaderCircle size={14} className="spin" /> : <Save size={14} />} Save as v{data.config.version + 1}
        </button>
      </div>
    </div>
  );
}

/* --------------------------------------------------------------- dry run -- */
function DryRunPanel({
  data,
  draft,
  disabledReason,
  dryRun,
  setDryRun,
  onStarted,
  token,
}: {
  data: AdminConfigResponse;
  draft: EditableAIConfig;
  disabledReason: string | null;
  dryRun: DryRunView | null;
  setDryRun: (v: DryRunView | null | ((prev: DryRunView | null) => DryRunView | null)) => void;
  onStarted: () => void;
  token: () => Promise<string>;
}) {
  const companies = useAsync((signal) => api.companies(signal), "admin-companies");
  const tickers = useMemo(() => (companies.data?.companies ?? []).flatMap((c) => (c.ticker ? [c.ticker] : [])), [companies.data]);
  const [ticker, setTicker] = useState("");
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const chosen = ticker || tickers[0] || "";
  const running = dryRun?.status === "RUNNING";
  const now = useNow(1_000);

  // Poll the DRY_RUN item until the agent finishes (or the API marks it stale).
  const pollId = running ? dryRun?.dry_run_id : null;
  useEffect(() => {
    if (!pollId) return;
    let cancelled = false;
    const id = window.setTimeout(async () => {
      try {
        const view = await adminApi.dryRun(pollId, await token());
        if (cancelled) return;
        setError(null);
        setDryRun(view);
      } catch (err) {
        if (!cancelled) setError(err instanceof Error ? err.message : String(err));
        if (!cancelled) setDryRun((prev) => (prev ? { ...prev } : prev)); // retry on the next tick
      }
    }, DRY_RUN_POLL_MS);
    return () => {
      cancelled = true;
      window.clearTimeout(id);
    };
  }, [pollId, dryRun, token, setDryRun]);

  const start = async () => {
    if (!chosen) return;
    setStarting(true);
    setError(null);
    try {
      const res = await adminApi.startDryRun({ ticker: chosen, config: draft }, await token());
      setDryRun({
        dry_run_id: res.dry_run_id,
        status: "RUNNING",
        ticker: res.ticker,
        actor: null,
        started_at: new Date().toISOString(),
        finished_at: null,
        result: null,
        trace: [],
        tokens: { input: 0, output: 0, total: 0 },
        estimated_cost_usd: null,
        model_id: null,
        effort: null,
        llm_calls: null,
        reason: null,
        error: null,
      });
      onStarted();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setStarting(false);
    }
  };

  const memo = dryRun?.result?.analysis ?? null;
  const elapsed = dryRun?.started_at ? Math.max(0, Math.round((now - Date.parse(dryRun.started_at)) / 1000)) : 0;

  return (
    <div className="card panel" style={{ background: "rgba(5,6,12,0.35)" }}>
      <div className="panel-head">
        <h3 className="panel-title" style={{ fontSize: "0.95rem" }}>
          <Play size={15} /> Dry run the draft
        </h3>
        <RealTokensWarning>
          <p>Draft config · nothing persisted · no e-mail.</p>
          <p>
            Runs the full graph asynchronously on the newest filing. It spends real tokens (charged to this month&apos;s AI
            spend) and uses a slot of the daily safety limit ({data.config.daily_analysis_safety_limit}/day).
          </p>
        </RealTokensWarning>
      </div>
      <div className="row" style={{ flexWrap: "wrap" }}>
        <select
          className="select"
          value={chosen}
          onChange={(e) => setTicker(e.target.value)}
          aria-label="Company"
          disabled={tickers.length === 0 || running}
        >
          {tickers.length === 0 && <option value="">{companies.loading ? "Loading…" : "No companies"}</option>}
          {tickers.map((t) => (
            <option key={t} value={t}>
              {t}
            </option>
          ))}
        </select>
        <button
          type="button"
          className="btn btn-sm btn-primary"
          disabled={!chosen || running || starting || disabledReason !== null}
          onClick={() => void start()}
          title={disabledReason ?? undefined}
        >
          {starting || running ? <LoaderCircle size={14} className="spin" /> : <Play size={14} />}
          {running ? `Running… ${elapsed}s` : "Dry run draft"}
        </button>
      </div>
      {data.spend.state === "hard_stop" && (
        <p className="text-warn" style={{ fontSize: "0.78rem", margin: "0.4rem 0 0" }}>
          The monthly AI hard stop is reached: this dry run spends beyond it.
        </p>
      )}
      {disabledReason && <p className="text-warn" style={{ fontSize: "0.78rem", margin: "0.4rem 0 0" }}>{disabledReason}</p>}
      {error && (
        <div className="notice notice-danger" style={{ marginTop: "0.6rem" }}>
          <TriangleAlert size={16} /> {error}
        </div>
      )}

      {dryRun && dryRun.status !== "RUNNING" && (
        <div className="dry-result">
          <div className="row" style={{ justifyContent: "space-between", flexWrap: "wrap" }}>
            <span className="row">
              <strong>{dryRun.ticker}</strong>
              {runPill(dryRun.status)}
              {dryRun.result?.form && <span className="pill pill-mono">{dryRun.result.form}</span>}
            </span>
            <span className="num muted" style={{ fontSize: "0.78rem" }}>
              {formatCount(dryRun.tokens.input)} in / {formatCount(dryRun.tokens.output)} out · {formatCostUsd(dryRun.estimated_cost_usd)}
              {dryRun.llm_calls !== null ? ` · ${dryRun.llm_calls} LLM calls` : ""}
            </span>
          </div>
          {dryRun.model_id && (
            <span className="muted" style={{ fontSize: "0.78rem" }}>
              {friendlyModelName(dryRun.model_id)}
              {dryRun.effort ? ` · ${dryRun.effort} effort` : ""}
            </span>
          )}
          {dryRun.error && <span className="text-danger" style={{ fontSize: "0.8rem" }}>{dryRun.error}</span>}
          {memo && (
            <>
              <p className="memo-text" style={{ fontSize: "0.85rem", margin: "0.3rem 0" }}>
                {memo.summary}
              </p>
              <span className="muted" style={{ fontSize: "0.78rem" }}>
                Confidence: {memo.confidence} · {memo.red_flags.length} red flag{memo.red_flags.length === 1 ? "" : "s"}
              </span>
              {memo.red_flags.length > 0 && (
                <ul className="dry-flags">
                  {memo.red_flags.map((f) => (
                    <li key={f.title}>
                      <span className={`pill ${f.severity === "high" ? "pill-danger" : f.severity === "medium" ? "pill-warn" : ""}`}>
                        {f.severity}
                      </span>{" "}
                      <strong>{f.title}</strong>
                      <span className="muted" style={{ display: "block", fontSize: "0.76rem" }}>
                        {f.evidence}
                      </span>
                    </li>
                  ))}
                </ul>
              )}
            </>
          )}
        </div>
      )}
    </div>
  );
}

/* ------------------------------------------------- earnings call analyze -- */
const TRANSCRIPT_POLL_MS = 8_000;
const QUARTER_RE = /^\d{4}Q[1-4]$/;

function TranscriptAnalyzePanel({
  available,
  token,
  onFinished,
}: {
  available: boolean;
  token: () => Promise<string>;
  onFinished: (runId: string) => void;
}) {
  const companies = useAsync((signal) => api.companies(signal), "admin-companies");
  const tickers = useMemo(() => (companies.data?.companies ?? []).flatMap((c) => (c.ticker ? [c.ticker] : [])), [companies.data]);
  const [ticker, setTicker] = useState("");
  const chosen = ticker || tickers[0] || "";
  const calls = useAsync((signal) => api.companyTranscripts(chosen, signal), chosen ? `admin-calls:${chosen}` : null);
  const stored = useMemo(() => (calls.data?.transcripts ?? []).filter((c) => c.status === "STORED"), [calls.data]);
  const [quarter, setQuarter] = useState("");
  const pickedQuarter = stored.some((c) => c.quarter === quarter) ? quarter : (stored[0]?.quarter ?? "");
  const [force, setForce] = useState(false);
  const [runId, setRunId] = useState<string | null>(null);
  const [status, setStatus] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);

  useEffect(() => {
    if (!runId) return;
    const controller = new AbortController();
    const id = window.setInterval(() => {
      api
        .agentRuns(controller.signal)
        .then(({ runs }) => {
          const run = runs.find((r) => r.run_id === runId);
          if (!run || !run.status) return;
          setStatus(run.status);
          if (run.status === "FAILED") setError(run.error ?? "The analysis failed.");
          if (run.status === "SKIPPED") setError(`Skipped: ${run.reason ?? "guardrail"}.`);
          if (run.status === "SUCCEEDED") onFinished(runId);
          setRunId(null);
        })
        .catch(() => undefined);
    }, TRANSCRIPT_POLL_MS);
    return () => {
      controller.abort();
      window.clearInterval(id);
    };
  }, [runId, onFinished]);

  const start = async () => {
    if (!chosen || !QUARTER_RE.test(pickedQuarter)) return;
    setStarting(true);
    setError(null);
    setStatus(null);
    try {
      const res = await adminApi.analyzeTranscript({ ticker: chosen, quarter: pickedQuarter, force }, await token());
      setRunId(res.execution_name);
      setStatus("RUNNING");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setStarting(false);
    }
  };

  const running = runId !== null;
  return (
    <div className="card panel" style={{ background: "rgba(5,6,12,0.35)" }}>
      <div className="panel-head">
        <h3 className="panel-title" style={{ fontSize: "0.95rem" }}>
          <Mic size={15} /> Analyze an earnings call
        </h3>
        <RealTokensWarning>
          <p>Active config · Step Functions · persisted.</p>
          <p>
            Runs the earnings call graph on the stored transcript. It spends real tokens and uses a daily analysis slot
            (shared with filing analyses). The run appears in the trace selector when it finishes.
          </p>
        </RealTokensWarning>
      </div>
      <div className="row" style={{ flexWrap: "wrap" }}>
        <select
          className="select"
          value={chosen}
          onChange={(e) => {
            setTicker(e.target.value);
            setQuarter("");
          }}
          aria-label="Company"
          disabled={tickers.length === 0 || running}
        >
          {tickers.length === 0 && <option value="">{companies.loading ? "Loading…" : "No companies"}</option>}
          {tickers.map((t) => (
            <option key={t} value={t}>
              {t}
            </option>
          ))}
        </select>
        <select
          className="select"
          value={pickedQuarter}
          onChange={(e) => setQuarter(e.target.value)}
          aria-label="Fiscal quarter"
          disabled={stored.length === 0 || running}
        >
          {stored.length === 0 && <option value="">{calls.loading ? "Loading…" : "No stored calls"}</option>}
          {stored.map((c) => (
            <option key={c.quarter} value={c.quarter}>
              {c.label}
              {c.analysis ? " · analyzed" : ""}
            </option>
          ))}
        </select>
        <label className="row muted" style={{ gap: "0.35rem", fontSize: "0.8rem", cursor: "pointer" }}>
          <input type="checkbox" checked={force} disabled={running} onChange={(e) => setForce(e.target.checked)} />
          Re-run
        </label>
        <button
          type="button"
          className="btn btn-sm btn-primary"
          disabled={!available || !pickedQuarter || running || starting}
          onClick={() => void start()}
        >
          {starting || running ? <LoaderCircle size={14} className="spin" /> : <Play size={14} />}
          {running ? "Running…" : "Analyze now"}
        </button>
      </div>
      {!available && <p className="text-warn" style={{ fontSize: "0.78rem", margin: "0.4rem 0 0" }}>The analyst workflow is not configured on this deployment.</p>}
      {status && !error && (
        <p className="muted" style={{ fontSize: "0.8rem", margin: "0.4rem 0 0" }}>
          Status: {runPill(status)}
        </p>
      )}
      {error && (
        <div className="notice notice-danger" style={{ marginTop: "0.6rem" }}>
          <TriangleAlert size={16} /> {error}
        </div>
      )}
    </div>
  );
}

/* ---------------------------------------------------- versions & audit -- */
function VersionsSection({
  data,
  active,
  token,
  reload,
}: {
  data: AdminConfigResponse;
  active: EditableAIConfig;
  token: () => Promise<string>;
  reload: () => void;
}) {
  const [open, setOpen] = useState<number | null>(null);
  const [confirm, setConfirm] = useState<number | null>(null);
  const [busy, setBusy] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);

  const rollback = async (version: number) => {
    setBusy(version);
    setError(null);
    try {
      await adminApi.rollback({ version }, await token());
      reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setBusy(null);
      setConfirm(null);
    }
  };

  return (
    <div className="grid-2 admin-pair versions-grid">
      <section className="card panel" id="versions">
        <div className="panel-head">
          <h2 className="panel-title">
            <History size={17} /> Versions
            <InfoPopover label="About config versions" width={260}>
              <p>Append-only: a rollback creates a new version with the old settings.</p>
            </InfoPopover>
          </h2>
          <span className="pill pill-mono">{data.versions.length}</span>
        </div>
        {error && (
          <div className="notice notice-danger" style={{ marginBottom: "0.6rem" }}>
            <TriangleAlert size={16} /> {error}
          </div>
        )}
        {data.versions.length === 0 ? (
          <div className="chart-empty" style={{ height: 80 }}>
            No saved versions: the agent runs the built-in default (v0)
          </div>
        ) : (
          <ol className="version-timeline">
            {data.versions.map((v) => (
              <VersionRow
                key={v.version}
                v={v}
                isActive={v.version === data.config.version}
                open={open === v.version}
                onToggle={() => setOpen(open === v.version ? null : v.version)}
                confirming={confirm === v.version}
                busy={busy === v.version}
                onRollback={() => (confirm === v.version ? void rollback(v.version) : setConfirm(v.version))}
                onCancel={() => setConfirm(null)}
                changes={diffConfigs(active, editableOf(v.config), data.graph)}
                graph={data.graph}
              />
            ))}
          </ol>
        )}
      </section>

      <section className="card panel" id="audit">
        <div className="panel-head">
          <h2 className="panel-title">
            <ScrollText size={17} /> Audit log
          </h2>
          <span className="muted" style={{ fontSize: "0.8rem" }}>
            Who changed what, when
          </span>
        </div>
        {data.audit.length === 0 ? (
          <div className="chart-empty" style={{ height: 80 }}>
            No changes recorded yet
          </div>
        ) : (
          <div className="table-wrap" style={{ maxHeight: 460 }}>
            <table className="data-table audit-table">
              <thead>
                <tr>
                  <th className="left">When / who</th>
                  <th className="left">Version</th>
                  <th className="left">Changes (old → new)</th>
                </tr>
              </thead>
              <tbody>
                {data.audit.map((a) => (
                  <tr key={`${a.changed_at}-${a.version}`}>
                    <td className="left text">
                      <span style={{ display: "block", fontSize: "0.8rem" }}>{formatDateTime(a.changed_at)}</span>
                      <span className="muted" style={{ fontSize: "0.72rem" }}>
                        {a.actor ?? "—"}
                      </span>
                    </td>
                    <td className="left">
                      <span className="row" style={{ gap: "0.3rem" }}>
                        v{a.version ?? "?"}
                        <span className={`pill ${a.action === "rollback" ? "pill-warn" : "pill-info"}`}>{a.action ?? "save"}</span>
                      </span>
                    </td>
                    <td className="left text audit-changes">
                      <span style={{ fontSize: "0.8rem" }}>{a.summary}</span>
                      {a.note && (
                        <span className="muted" style={{ display: "block", fontSize: "0.74rem", fontStyle: "italic" }}>
                          “{a.note}”
                        </span>
                      )}
                      {a.changes.length > 0 && <DiffList changes={a.changes} graph={data.graph} empty="" />}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}

function VersionRow({
  v,
  isActive,
  open,
  onToggle,
  confirming,
  busy,
  onRollback,
  onCancel,
  changes,
  graph,
}: {
  v: ConfigVersion;
  isActive: boolean;
  open: boolean;
  onToggle: () => void;
  confirming: boolean;
  busy: boolean;
  onRollback: () => void;
  onCancel: () => void;
  changes: ConfigChange[];
  graph: GraphStructure;
}) {
  return (
    <li className={`vt-item${isActive ? " active" : ""}${v.action === "rollback" ? " rollback" : ""}`}>
      <span className="vt-dot" aria-hidden="true" />
      <div className="vt-card">
        <div className="row" style={{ justifyContent: "space-between", flexWrap: "wrap" }}>
          <span className="row" style={{ gap: "0.4rem" }}>
            <strong className="num">v{v.version}</strong>
            {isActive && <span className="pill pill-ok">Active</span>}
            {v.action === "rollback" && <span className="pill pill-warn">rollback</span>}
            <span className="muted" style={{ fontSize: "0.78rem" }}>
              {friendlyModelName(v.config.default_model_id)}
            </span>
          </span>
          {!isActive && (
            <span className="row" style={{ gap: "0.3rem" }}>
              <button type="button" className="btn btn-sm btn-ghost" onClick={onToggle} aria-expanded={open}>
                <GitCompare size={13} /> Diff
              </button>
              {confirming ? (
                <span className="confirm-inline">
                  Roll back to v{v.version}?
                  <button type="button" className="btn btn-sm btn-danger" onClick={onRollback} disabled={busy}>
                    {busy ? <LoaderCircle size={13} className="spin" /> : <RotateCcw size={13} />} Confirm
                  </button>
                  <button type="button" className="btn btn-sm btn-ghost" onClick={onCancel} disabled={busy}>
                    Cancel
                  </button>
                </span>
              ) : (
                <button type="button" className="btn btn-sm" onClick={onRollback}>
                  <RotateCcw size={13} /> Rollback
                </button>
              )}
            </span>
          )}
        </div>
        <span className="muted" style={{ fontSize: "0.74rem" }} title={formatDateTime(v.updated_at)}>
          {formatDateTime(v.updated_at)} · {v.updated_by ?? "—"}
          {v.note ? ` · “${v.note}”` : ""}
        </span>
        {open && !isActive && (
          <div style={{ marginTop: "0.5rem" }}>
            <span className="muted" style={{ fontSize: "0.74rem" }}>
              Active → v{v.version} (what a rollback would change):
            </span>
            <DiffList changes={changes} graph={graph} empty="Identical to the active config" />
          </div>
        )}
      </div>
    </li>
  );
}
