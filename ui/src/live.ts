// `mailo-events/1` (docs/workspace-app.md): the live event stream, and a fold of the events
// into a partial case bundle so the replay components can render a run while it happens.

import {
  SCHEMA, dedupeIssues, safeRecommendation, type Account, type Agent, type Bundle, type CitationCheck,
  type CpLink, type Obligations, type OpenIssue, type Token, type TraceEvent, type Tx,
} from "./bundle";

/** The orchestrator's one-call gateway hops (`case_lead:duty-check`, `:low-priority`,
 *  `:vendor-screen`, `:triage-read`): a role id with a `:<purpose>` suffix. */
const isOneCallHop = (id: string): boolean => /^[a-z_]+:[a-z-]+$/.test(id);

export const EVENTS_SCHEMA = "mailo-events/1";
export const TERMINAL = new Set(["run_finished", "run_error"]);
export type ReviewMode = "none" | "optional" | "required";

/** Every event carries the envelope; the other fields depend on `type`. */
export interface LiveEvent {
  schema: string;
  seq: number;
  type: string;
  run_id: string;
  case_id: string | null;
  ts: string;
  t_ms: number;
  [k: string]: unknown;
}

export const STEP_ORDER = [
  "open_case", "triage", "investigate", "obligations", "draft", "check", "verify", "revise",
  "vendor_screen", "failsafe", "recommend", "human_review", "finalize",
] as const;

export type StepState = "pending" | "active" | "done" | "error";

export interface RunMeta {
  runId: string;
  status: "queued" | "running" | "awaiting_review" | "case_file_ready" | "error";
  alertTx: number | null;
  review: ReviewMode;
  runner: string | null;
  replayOf: string | null;
  caseId: string | null;
  position: number | null;
  steps: Record<string, StepState>;
  reviewRequest: { recommendation: string; options: string[]; n_open_issues?: number;
    recommendation_source?: string; review_mode?: string } | null;
  reviewRecorded: { decision: string; approver: string } | null;
  error: string | null;
  caseFile: string | null;
  recommendation: string | null;
}

type Obj = Record<string, unknown>;
const isObj = (v: unknown): v is Obj => typeof v === "object" && v !== null && !Array.isArray(v);
const arr = <T>(v: unknown): T[] => (Array.isArray(v) ? (v as T[]) : []);
const num = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);
const str = (v: unknown): string | null => (typeof v === "string" ? v : null);

function token(v: unknown): Token {
  const t = isObj(v) ? v : {};
  return {
    tools: arr<string>(t.tools),
    read_only: typeof t.read_only === "boolean" ? t.read_only : null,
    expires_at: str(t.expires_at),
    hop_signed: typeof t.hop_signed === "boolean" ? t.hop_signed : null,
    n_accounts: num(t.n_accounts),
  };
}

function emptyBundle(runId: string): Bundle {
  return {
    schema: SCHEMA,
    generated_at: null,
    fixture: false,
    case: {
      case_id: runId, created_at: null, note: null,
      alert: { tx_id: null, timestamp: null, from_account: null, to_account: null, amount: null,
        currency: null, payment_format: null },
      accounts: [],
      triage: { detector_score: null, reranker_score: null, percentile: null, rank: null, of: null,
        detector_model: null, reranker_model: null },
      recommendation: "escalate_for_review",
      typology: { name: null, confidence: null, named_by: null, verifier_name: null,
        verifier_agrees: null, views: {} },
      open_issues: [],
      run: { model: null, n_agent_runs: null, wall_s: null, revised: null },
      obligations: null, vendor_screening: null, low_priority_gate: null, session_taint: [],
      models: {},
    },
    graph: { accounts: [], transactions: [], links: [] },
    trace: { agents: [], events: [] },
    report: { narrative_md: "", citations: [], checks: [],
      verifier: { checked_by: null, n_pass: 0, n_fail: 0, n_unchecked: 0 } },
    // a live run has no verified audit summary yet; the finished case file carries it
    audit: { present: false, verified: false, n_events: 0, head_seq: null, head_hash: null,
      expected_head: null, anchor_seq: null, n_after_anchor: 0, first_bad_seq: null, reason: "the audit chain is checked when the case file is ready",
      n_allow: 0, n_deny: 0 },
    policies: {},
  };
}

/** Fold the events received so far into run metadata and a partial bundle. Pure. */
export function foldEvents(runId: string, events: LiveEvent[]): { meta: RunMeta; bundle: Bundle } {
  const b = emptyBundle(runId);
  const meta: RunMeta = {
    runId, status: "queued", alertTx: null, review: "none", runner: null, replayOf: null,
    caseId: null, position: null, steps: {}, reviewRequest: null, reviewRecorded: null,
    error: null, caseFile: null, recommendation: null,
  };
  const agents = new Map<string, Agent>();
  const txs = new Map<number, Tx>();
  const links = new Map<string, CpLink>();
  const trace: TraceEvent[] = [];
  let cpN = 0;
  let recommendation: unknown = null;
  // Close agents that will get no agent_finished (a one-call hop once its step is over; every
  // agent once the run ends), so the trace never shows them active forever.
  const closeAgents = (t: number, which: (a: Agent) => boolean, status: string) => {
    for (const a of agents.values()) {
      if (a.status !== "running" || !which(a)) continue;
      agents.set(a.agent_id, { ...a, end_ms: t, status });
      trace.push({ idx: trace.length, t_ms: t, kind: "agent_end", agent_id: a.agent_id, chain: a.chain, status });
    }
  };

  for (const e of events) {
    const t = e.t_ms;
    switch (e.type) {
      case "run_queued":
        meta.position = num(e.position);
        meta.alertTx = num(e.alert_tx);
        break;
      case "run_started":
        meta.status = "running";
        meta.alertTx = num(e.alert_tx);
        meta.review = (["optional", "required"].includes(String(e.review)) ? e.review : "none") as ReviewMode;
        meta.runner = str(e.runner);
        meta.replayOf = str(e.replay_of);
        break;
      case "case_opened": {
        meta.caseId = str(e.case_id);
        b.case.case_id = meta.caseId ?? runId;
        const c = isObj(e.case) ? e.case : {};
        if (isObj(c.alert)) b.case.alert = { ...b.case.alert, ...(c.alert as Obj) } as Bundle["case"]["alert"];
        if (Array.isArray(c.accounts)) b.case.accounts = c.accounts as string[];
        if (isObj(c.triage)) b.case.triage = { ...b.case.triage, ...(c.triage as Obj) } as Bundle["case"]["triage"];
        break;
      }
      case "step_started":
        meta.steps[String(e.step)] = "active";
        break;
      case "step_finished":
        meta.steps[String(e.step)] = e.status === "error" ? "error" : "done";
        closeAgents(t, (a) => isOneCallHop(a.agent_id), e.status === "error" ? "ERROR" : "OK");
        break;
      case "agent_started": {
        const id = String(e.agent_id);
        const chain = arr<string>(e.chain);
        const tok = token(e.token);
        agents.set(id, {
          agent_id: id, role: str(e.role) ?? id, parent: str(e.parent), chain: chain.length ? chain : [id],
          token: tok, start_ms: t, end_ms: null, status: "running",
        });
        trace.push({ idx: trace.length, t_ms: t, kind: chain.length > 1 ? "delegation" : "agent_start",
          agent_id: chain.length > 1 ? (chain[chain.length - 2] ?? id) : id, target: id,
          chain: chain.length ? chain : [id], token: tok });
        break;
      }
      case "agent_finished": {
        const id = String(e.agent_id);
        const a = agents.get(id);
        const status = str(e.status) ?? "OK";
        if (a) agents.set(id, { ...a, end_ms: t, status });
        trace.push({ idx: trace.length, t_ms: t, kind: "agent_end", agent_id: id,
          chain: arr<string>(e.chain).length ? arr<string>(e.chain) : (a?.chain ?? [id]), status });
        break;
      }
      case "tool_call": {
        const idx = trace.length;
        const agentId = String(e.agent_id);
        const decision = e.decision === "deny" ? "deny" : "allow";
        const returned = arr<number>(e.returned_tx_ids);
        const accounts = arr<string>(e.returned_accounts);
        const args = isObj(e.args) ? (e.args as Record<string, string | number | null>) : {};
        trace.push({
          idx, t_ms: t, kind: "tool_call", agent_id: agentId,
          chain: arr<string>(e.chain).length ? arr<string>(e.chain) : (agents.get(agentId)?.chain ?? [agentId]),
          tool: String(e.tool), decision, policy_reasons: arr<string>(e.policy_reasons),
          denial: Array.isArray(e.denial) ? (e.denial as { rule: string; reason: string }[]) : null,
          args, returned_tx_ids: returned, returned_accounts: accounts,
          truncated: typeof e.truncated === "boolean" ? e.truncated : null,
          audit_seq: num(e.audit_seq), audit_match: "ok", duration_ms: num(e.duration_ms),
          is_error: typeof e.is_error === "boolean" ? e.is_error : null,
        });
        for (const r of arr<Obj>(e.records)) {
          const id = num(r.tx_id);
          if (id == null) continue;
          const prev = txs.get(id);
          const by = new Set(prev?.retrieved_by ?? []);
          by.add(agentId);
          txs.set(id, {
            tx_id: id, timestamp: str(r.timestamp), from: str(r.from_account), to: str(r.to_account),
            amount_paid: num(r.amount_paid), amount_received: num(r.amount_received),
            payment_currency: str(r.payment_currency), receiving_currency: str(r.receiving_currency),
            payment_format: str(r.payment_format), retrieved_by: [...by],
            first_seen_event: prev?.first_seen_event ?? idx, cited: false, is_alert: false,
          });
        }
        if (String(e.tool) === "counterparties" && decision === "allow" && typeof args.account === "string") {
          for (const acc of accounts) {
            if (acc === args.account) continue;
            const key = `${args.account}|${acc}`;
            if (!links.has(key)) {
              cpN += 1;
              links.set(key, { id: `cp-${cpN}`, from: args.account, to: acc, kind: "counterparty",
                first_seen_event: idx, retrieved_by: [agentId] });
            }
          }
        }
        break;
      }
      case "report_updated":
        if (typeof e.narrative_md === "string") b.report.narrative_md = e.narrative_md;
        if (Array.isArray(e.citations)) b.report.citations = e.citations as number[];
        if (Array.isArray(e.checks)) b.report.checks = e.checks as CitationCheck[];
        if (isObj(e.verifier)) b.report.verifier = { ...b.report.verifier, ...(e.verifier as Obj) } as Bundle["report"]["verifier"];
        if (isObj(e.typology)) {
          b.case.typology = { ...b.case.typology, ...(e.typology as Obj),
            views: isObj((e.typology as Obj).views) ? ((e.typology as Obj).views as Record<string, string>) : {} };
        }
        if (Array.isArray(e.open_issues)) {
          b.case.open_issues = dedupeIssues((e.open_issues as Partial<OpenIssue>[]).map((i, n) => ({
            id: i.id ?? `OI-${n + 1}`,
            severity: i.severity === "high" || i.severity === "low" ? i.severity : "medium",
            raised_by: i.raised_by ?? null, text: i.text ?? "",
            ...(Array.isArray(i.rounds) ? { rounds: i.rounds } : {}),
          })));
        }
        if (isObj(e.obligations)) {
          b.case.obligations = { ...(b.case.obligations ?? {}), ...(e.obligations as Obj) } as Obligations;
        }
        if (e.recommendation != null) recommendation = e.recommendation;
        break;
      case "review_requested":
        meta.status = "awaiting_review";
        meta.reviewRequest = {
          recommendation: String(e.recommendation), options: arr<string>(e.options),
          n_open_issues: num(e.n_open_issues) ?? undefined,
          recommendation_source: str(e.recommendation_source) ?? undefined,
          review_mode: str(e.review_mode) ?? undefined,
        };
        break;
      case "review_recorded":
        meta.status = "running";
        meta.reviewRequest = null;
        meta.reviewRecorded = { decision: String(e.decision), approver: String(e.approver ?? "") };
        break;
      case "run_finished":
        closeAgents(t, () => true, "OK");
        meta.status = "case_file_ready";
        meta.caseFile = str(e.case_file);
        if (e.recommendation != null) recommendation = e.recommendation;
        break;
      case "run_error":
        closeAgents(t, () => true, "ERROR");
        meta.status = "error";
        meta.error = str(e.message) ?? "the run failed";
        break;
    }
  }

  b.case.recommendation = safeRecommendation(recommendation).rec;
  meta.recommendation = recommendation == null ? null : b.case.recommendation;
  const alertTx = b.case.alert.tx_id;
  const cited = new Set(b.report.citations);
  if (alertTx != null && !txs.has(alertTx) && b.case.alert.from_account && b.case.alert.to_account) {
    txs.set(alertTx, {
      tx_id: alertTx, timestamp: b.case.alert.timestamp, from: b.case.alert.from_account,
      to: b.case.alert.to_account, amount_paid: b.case.alert.amount, amount_received: null,
      payment_currency: b.case.alert.currency, receiving_currency: null,
      payment_format: b.case.alert.payment_format, retrieved_by: [], first_seen_event: null,
      cited: false, is_alert: true,
    });
  }
  const txList = [...txs.values()].map((x) => ({ ...x, cited: cited.has(x.tx_id), is_alert: x.tx_id === alertTx }));
  const inCase = new Set(b.case.accounts);
  const party = new Set([b.case.alert.from_account, b.case.alert.to_account].filter(Boolean) as string[]);
  const counts = new Map<string, number>();
  for (const x of txList) for (const a of [x.from, x.to]) if (a) counts.set(a, (counts.get(a) ?? 0) + 1);
  for (const l of links.values()) for (const a of [l.from, l.to]) if (!counts.has(a)) counts.set(a, 0);
  const ids = new Set<string>([...inCase, ...party, ...counts.keys()]);
  const accounts: Account[] = [...ids].map((id) => ({
    id, in_case: inCase.has(id), alert_party: party.has(id), n_tx: counts.get(id) ?? 0,
  }));
  const allAgents = [...agents.values()];
  b.graph = { accounts, transactions: txList, links: [...links.values()] };
  b.trace = { agents: allAgents, events: trace };
  b.case.run = { model: null, n_agent_runs: allAgents.length || null, wall_s: null, revised: null };
  const calls = trace.filter((x) => x.kind === "tool_call");
  b.audit.n_allow = calls.filter((x) => x.kind === "tool_call" && x.decision === "allow").length;
  b.audit.n_deny = calls.length - b.audit.n_allow;
  b.audit.n_events = calls.length;
  if (!b.report.verifier.n_pass && !b.report.verifier.n_fail && b.report.checks.length) {
    b.report.verifier = {
      ...b.report.verifier,
      n_pass: b.report.checks.filter((c) => c.status === "pass").length,
      n_fail: b.report.checks.filter((c) => c.status === "fail").length,
      n_unchecked: b.report.checks.filter((c) => c.status === "unchecked").length,
    };
  }
  return { meta, bundle: b };
}
