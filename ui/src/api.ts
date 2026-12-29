// Client for the workspace backend (src/aml_triage/service/app.py; docs/workspace-app.md).
// All paths are relative, so the built UI works when served by scripts/serve.py and in
// `npm run dev` (vite proxies /api to the backend).

export interface Health {
  ok: boolean;
  events_schema: string;
  runner: string;
  review: "none" | "optional" | "required";
  busy: boolean;
  queued: number;
  n_alerts: number;
}

export interface Reason {
  text: string;
  feature: string | null;
  contribution: number | null;
}

export interface QueueItem {
  rank: number;
  of: number;
  alert_tx: number;
  timestamp: string | null;
  from_account: string | null;
  to_account: string | null;
  amount: number | null;
  currency: string | null;
  payment_format: string | null;
  detector_score: number | null;
  reranker_score: number | null;
  percentile: number | null;
  calibrated_probability: number | null;
  reasons: Reason[];
  status: string;
  run_id: string | null;
  case_id: string | null;
  recorded: boolean;
  /** the analyst's latest call on the case file, if any */
  decision?: AnalystDecision | null;
  assignee?: string | null;
}

export interface QueuePage {
  items: QueueItem[];
  total: number;
  offset: number;
  limit: number;
  columns: { calibrated_probability: boolean; reasons: boolean };
}

export interface RunInfo {
  run_id: string;
  alert_tx: number;
  status: string;
  case_id: string | null;
  recommendation: string | null;
  replay_of: string | null;
  error: string | null;
  created_at: string | null;
  started_at: string | null;
  finished_at: string | null;
  n_events: number;
}

export interface CaseEntry {
  case_id: string;
  source: "workspace" | "recorded" | "fixture";
  run_id: string | null;
  alert_tx: number | null;
  recommendation: string;
  typology?: string | null;
  replay_of: string | null;
  finished_at: string | null;
  decision?: AnalystDecision | null;
  assignee?: string | null;
}

/** The analyst's own call on a case file (service/decisions.py); the agents only draft. */
export type AnalystDecision = "escalate" | "no_further_action";
export type DecisionKind = AnalystDecision | "assign" | "note";

export interface DecisionRecord {
  seq: number;
  ts: string;
  decision: DecisionKind;
  analyst: string;
  note: string;
}

export interface DecisionState {
  case_id: string;
  decision: { decision: AnalystDecision; analyst: string; ts: string; note: string } | null;
  assignee: string | null;
  n_records: number;
  records: DecisionRecord[];
  log_verified: boolean;
}

async function json<T>(res: Response): Promise<T> {
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error((body as { error?: string }).error ?? `HTTP ${res.status}`);
  return body as T;
}

export async function getHealth(): Promise<Health | null> {
  try {
    const res = await fetch("api/health", { headers: { accept: "application/json" } });
    if (!res.ok || !(res.headers.get("content-type") ?? "").includes("json")) return null;
    const h = (await res.json()) as Health;
    return h.ok ? h : null;
  } catch {
    return null;
  }
}

export const getQueue = (offset: number, limit: number) =>
  fetch(`api/queue?offset=${offset}&limit=${limit}`).then((r) => json<QueuePage>(r));

export const startInvestigation = (alertTx: number) =>
  fetch("api/investigations", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ alert_tx: alertTx }),
  }).then((r) => json<RunInfo>(r));

export const getRuns = () => fetch("api/runs").then((r) => json<{ runs: RunInfo[] }>(r));
export const getRun = (id: string) => fetch(`api/runs/${encodeURIComponent(id)}`).then((r) => json<RunInfo>(r));
export const getCases = () => fetch("api/cases").then((r) => json<{ cases: CaseEntry[] }>(r));
export const getCase = (id: string) =>
  fetch(`api/cases/${encodeURIComponent(id)}`).then((r) => json<unknown>(r));

export const submitReview = (runId: string, decision: string, approver: string, note: string) =>
  fetch(`api/runs/${encodeURIComponent(runId)}/review`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ decision, approver, note }),
  }).then((r) => json<RunInfo>(r));

export const eventsUrl = (runId: string) => `api/runs/${encodeURIComponent(runId)}/events`;

export const getDecisions = (caseId: string) =>
  fetch(`api/cases/${encodeURIComponent(caseId)}/decisions`).then((r) => json<DecisionState>(r));

export const recordDecision = (caseId: string, decision: DecisionKind, analyst: string, note: string) =>
  fetch(`api/cases/${encodeURIComponent(caseId)}/decisions`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ decision, analyst, note }),
  }).then((r) => json<DecisionState>(r));
