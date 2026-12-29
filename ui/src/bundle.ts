// Types for `mailo-case-bundle/1` (written by scripts/export_case.py; spec in docs/dashboard.md)
// and a thin adapter that checks a loaded bundle and fills safe defaults.

export const SCHEMA = "mailo-case-bundle/1";

export type Recommendation = "escalate_for_review" | "low_priority_for_review";

export interface Triage {
  detector_score: number | null;
  reranker_score: number | null;
  percentile: number | null;
  rank: number | null;
  of: number | null;
  detector_model: string | null;
  reranker_model: string | null;
}

export interface OpenIssue {
  id: string;
  severity: "high" | "medium" | "low";
  raised_by: string | null;
  text: string;
  /** checker / verifier rounds that raised this text (identical issues are merged) */
  rounds?: number[];
}

/** One reporting duty from the duty check (assistant/duties.py via scripts/export_case.py). */
export interface Duty {
  duty: string | null;
  cite: string | null;
  party: string | null;
  party_role: string | null;
  alert_party: boolean;
  covers_alert: boolean;
  n_tx: number;
  transaction_ids: number[];
  total_cad: number | null;
  deadline: string | null;
}

/** The orchestrator's duty check: rules-as-code, no model. Lists are capped; counts are not. */
export interface Obligations {
  ran: boolean;
  duties_checked: boolean;
  status: string | null;
  decision?: "allow" | "deny" | null;
  open_duties: number | null;
  needs_human_count: number | null;
  n_data_warnings: number | null;
  n_alert_party_duties?: number;
  /** informational: other case accounts' duties / judgement items (never block) */
  case_set_open_duties?: number | null;
  case_set_needs_human?: number | null;
  n_duties?: number;
  duties?: Duty[];
  needs_human?: { kind: string | null; reason: string | null; n_items: number; n_tx: number; covers_alert: boolean }[];
  data_warnings?: { kind: string | null; reason: string | null; n_tx: number }[];
  not_evaluated?: string[];
  error?: string | null;
  rules_version?: string | null;
}

export interface VendorScreening {
  status: string | null;
  trust: "untrusted" | "trusted" | null;
  origin: string | null;
  n_parties: number | null;
  n_screened: number | null;
  n_hits: number | null;
  n_errors: number;
  results: { account: string | null; hit: boolean; matches: { list: string | null; category: string | null }[] }[];
  data_warnings: { kind: string | null; reason: string | null }[];
}

export interface LowPriorityGate {
  ran: boolean;
  allowed: boolean;
  decision: "allow" | "deny" | null;
  rule: string | null;
  policy_reasons: string[];
  source: string | null;
}

export interface SessionTaint {
  agent_id: string;
  role: string | null;
  purpose: string | null;
  tainted: boolean;
  launch: string[];
  sources: string[];
}

export interface CaseInfo {
  case_id: string;
  created_at: string | null;
  note: string | null;
  alert: {
    tx_id: number | null;
    timestamp: string | null;
    from_account: string | null;
    to_account: string | null;
    amount: number | null;
    currency: string | null;
    payment_format: string | null;
  };
  accounts: string[];
  triage: Triage;
  recommendation: Recommendation;
  typology: {
    name: string | null;
    confidence: number | null;
    named_by: string | null;
    verifier_name: string | null;
    verifier_agrees: boolean | null;
    /** each agent's own typology call (the verifier's is blind); may be empty */
    views: Record<string, string>;
  };
  open_issues: OpenIssue[];
  /** how the recorded run was made; all null for the fixture */
  run: { model: string | null; n_agent_runs: number | null; wall_s: number | null; revised: boolean | null };
  /** the workflow's own checks (cases from 2026-12-29 on); null / empty for older bundles */
  obligations: Obligations | null;
  vendor_screening: VendorScreening | null;
  /** asked only when the draft recommendation was low priority */
  low_priority_gate: LowPriorityGate | null;
  session_taint: SessionTaint[];
  /** model per agent role */
  models: Record<string, string>;
}

export interface Account {
  id: string;
  in_case: boolean;
  alert_party: boolean;
  n_tx: number;
}

export interface Tx {
  tx_id: number;
  timestamp: string | null;
  from: string | null;
  to: string | null;
  amount_paid: number | null;
  amount_received: number | null;
  payment_currency: string | null;
  receiving_currency: string | null;
  payment_format: string | null;
  retrieved_by: string[];
  first_seen_event: number | null;
  cited: boolean;
  is_alert: boolean;
}

/** A counterparty aggregate: `counterparties(account)` returned this account (no transactions). */
export interface CpLink {
  id: string;
  from: string;
  to: string;
  kind: "counterparty";
  first_seen_event: number | null;
  retrieved_by: string[];
}

export interface Token {
  tools: string[];
  read_only: boolean | null;
  expires_at: string | null;
  hop_signed: boolean | null;
  n_accounts: number | null;
}

export interface Agent {
  agent_id: string;
  role: string | null;
  parent: string | null;
  chain: string[];
  token: Token;
  start_ms: number | null;
  end_ms: number | null;
  status: string;
}

export interface Denial {
  rule: string;
  reason: string;
}

interface EventBase {
  idx: number;
  t_ms: number | null;
  agent_id: string;
  chain: string[];
}

export interface ToolCallEvent extends EventBase {
  kind: "tool_call";
  tool: string;
  decision: "allow" | "deny";
  policy_reasons: string[];
  denial: Denial[] | null;
  args: Record<string, string | number | null>;
  returned_tx_ids: number[];
  returned_accounts: string[];
  truncated: boolean | null;
  audit_seq: number | null;
  audit_match: "ok" | "missing" | "mismatch" | "audit_only";
  duration_ms: number | null;
  /** the call reached the tool and failed (from spans, or a gap in the tool server's ledger) */
  is_error?: boolean | null;
}

export interface DelegationEvent extends EventBase {
  kind: "delegation" | "agent_start";
  target: string;
  token: Token;
}

export interface AgentEndEvent extends EventBase {
  kind: "agent_end";
  status: string;
}

export type TraceEvent = ToolCallEvent | DelegationEvent | AgentEndEvent;

export interface CitationCheck {
  tx_id: number;
  status: "pass" | "fail" | "unchecked";
  fields_checked: string[];
  mismatches: { field: string | null; cited: string | null; record: string | null }[];
  claims?: number[]; // claims-first: the claim ids resting on this record
}

/** A claims-first draft's typed claim (docs/claims.md): no claim text, code status + verdict. */
export interface Claim {
  id: number;
  kind: string | null;
  status: string;
  verdict: string | null;
  verdict_reason: string | null;
  taint: string[]; // "memo_text" = rests on memo-derived evidence
  flag: "model_output" | "analyst_opinion" | null;
  tx_ids: number[];
  issues: string[];
}

export interface Audit {
  present: boolean;
  verified: boolean;
  n_events: number;
  head_seq: number | null;
  head_hash: string | null;
  expected_head: string | null;
  /** seq of the anchored head when the head was anchored mid-chain (null: head = last record) */
  anchor_seq: number | null;
  /** records appended after the anchored head (e.g. the final workflow step record) */
  n_after_anchor: number;
  first_bad_seq: number | null;
  reason: string | null;
  n_allow: number;
  n_deny: number;
}

export interface Bundle {
  schema: string;
  generated_at: string | null;
  fixture: boolean;
  case: CaseInfo;
  graph: { accounts: Account[]; transactions: Tx[]; links: CpLink[] };
  trace: { agents: Agent[]; events: TraceEvent[] };
  report: {
    narrative_md: string;
    citations: number[];
    checks: CitationCheck[];
    claims?: Claim[];
    verifier: {
      checked_by: string | string[] | null; n_pass: number; n_fail: number; n_unchecked: number;
    };
  };
  audit: Audit;
  policies: Record<string, string>;
}

export interface IndexEntry {
  case_id: string;
  file: string;
  fixture?: boolean;
  recommendation?: string;
  typology?: string | null;
  alert_tx?: number | null;
  generated_at?: string;
  /** the case the dashboard opens first */
  default?: boolean;
}

type Obj = Record<string, unknown>;
const isObj = (v: unknown): v is Obj => typeof v === "object" && v !== null && !Array.isArray(v);
const arr = <T>(v: unknown): T[] => (Array.isArray(v) ? (v as T[]) : []);

/** The only two recommendations the dashboard can show. Anything else becomes
 *  escalate_for_review: agents only draft, and a person makes every decision. */
export function safeRecommendation(raw: unknown): { rec: Recommendation; coerced: boolean } {
  if (raw === "low_priority_for_review") return { rec: raw, coerced: false };
  return { rec: "escalate_for_review", coerced: raw !== "escalate_for_review" };
}

/** One issue per distinct text: identical texts (one per verify round, or the same issue
 *  copied into the verification block) are merged, keeping the latest and the rounds. */
export function dedupeIssues(issues: OpenIssue[]): OpenIssue[] {
  const merged = new Map<string, OpenIssue>();
  for (const i of issues) {
    const key = String(i.text ?? "").split(/\s+/).filter(Boolean).join(" ").toLowerCase();
    const old = merged.get(key);
    const rounds = new Set<number>([...(old?.rounds ?? []), ...(i.rounds ?? [])]);
    merged.delete(key);
    merged.set(key, rounds.size ? { ...i, rounds: [...rounds].sort((a, b) => a - b) } : { ...i });
  }
  return [...merged.values()];
}

/** "raised in round 2" / "raised in rounds 1, 2" (empty when unknown). */
export function roundsText(rounds: number[] | undefined): string {
  if (!rounds?.length) return "";
  return `raised in round${rounds.length > 1 ? "s" : ""} ${rounds.join(", ")}`;
}

/** Check a parsed JSON value and return a Bundle the components can rely on. */
export function parseBundle(raw: unknown): { bundle: Bundle; warnings: string[] } {
  if (!isObj(raw)) throw new Error("Not a case bundle: expected a JSON object.");
  const warnings: string[] = [];
  const schema = typeof raw.schema === "string" ? raw.schema : "";
  if (!schema.startsWith("mailo-case-bundle/")) {
    throw new Error(`Not a case bundle: schema is "${schema || "missing"}", expected "${SCHEMA}".`);
  }
  if (schema !== SCHEMA) warnings.push(`Bundle schema ${schema}; this dashboard reads ${SCHEMA}.`);
  if (!isObj(raw.case) || typeof raw.case.case_id !== "string") {
    throw new Error("Not a case bundle: case.case_id is missing.");
  }

  const c = raw.case as unknown as CaseInfo;
  const { rec, coerced } = safeRecommendation(c.recommendation);
  const issues = dedupeIssues(arr<OpenIssue>(c.open_issues));
  if (coerced) {
    warnings.push("Unknown recommendation in the bundle; shown as Escalate for review.");
    issues.push({
      id: "UI-1",
      severity: "high",
      raised_by: "dashboard",
      text: "The bundle's recommendation was not one the dashboard shows. It is displayed as "
        + "Escalate for review for a person to decide.",
    });
  }
  const graph = isObj(raw.graph) ? raw.graph : {};
  const trace = isObj(raw.trace) ? raw.trace : {};
  const report = isObj(raw.report) ? raw.report : {};
  const audit = isObj(raw.audit) ? raw.audit : {};
  const nullTriage: Triage = {
    detector_score: null, reranker_score: null, percentile: null, rank: null, of: null,
    detector_model: null, reranker_model: null,
  };

  const bundle: Bundle = {
    schema,
    generated_at: typeof raw.generated_at === "string" ? raw.generated_at : null,
    fixture: raw.fixture === true,
    case: {
      ...c,
      alert: isObj(c.alert) ? c.alert : ({} as CaseInfo["alert"]),
      accounts: arr<string>(c.accounts),
      triage: { ...nullTriage, ...(isObj(c.triage) ? c.triage : {}) },
      recommendation: rec,
      typology: {
        name: null, confidence: null, named_by: null, verifier_name: null, verifier_agrees: null,
        ...(isObj(c.typology) ? c.typology : {}),
        views: isObj(c.typology) && isObj(c.typology.views)
          ? (c.typology.views as Record<string, string>)
          : {},
      },
      open_issues: issues,
      run: {
        model: null, n_agent_runs: null, wall_s: null, revised: null,
        ...(isObj(c.run) ? c.run : {}),
      },
      obligations: isObj(c.obligations) ? (c.obligations as Obligations) : null,
      vendor_screening: isObj(c.vendor_screening) ? (c.vendor_screening as VendorScreening) : null,
      low_priority_gate: isObj(c.low_priority_gate) ? (c.low_priority_gate as LowPriorityGate) : null,
      session_taint: arr<SessionTaint>(c.session_taint),
      models: isObj(c.models) ? (c.models as Record<string, string>) : {},
    },
    graph: {
      accounts: arr<Account>(graph.accounts),
      transactions: arr<Tx>(graph.transactions),
      links: arr<CpLink>(graph.links),
    },
    trace: {
      agents: arr<Agent>(trace.agents),
      events: arr<TraceEvent>(trace.events).map((e, i) => ({ ...e, idx: i })),
    },
    report: {
      narrative_md: typeof report.narrative_md === "string" ? report.narrative_md : "",
      citations: arr<number>(report.citations),
      checks: arr<CitationCheck>(report.checks),
      ...(Array.isArray(report.claims) ? { claims: arr<Claim>(report.claims) } : {}),
      verifier: isObj(report.verifier)
        ? (report.verifier as Bundle["report"]["verifier"])
        : { checked_by: null, n_pass: 0, n_fail: 0, n_unchecked: 0 },
    },
    audit: {
      present: audit.present !== false,
      verified: audit.verified === true,
      n_events: Number(audit.n_events ?? 0),
      head_seq: (audit.head_seq as number | null) ?? null,
      head_hash: (audit.head_hash as string | null) ?? null,
      expected_head: (audit.expected_head as string | null) ?? null,
      anchor_seq: (audit.anchor_seq as number | null) ?? null,
      n_after_anchor: Number(audit.n_after_anchor ?? 0),
      first_bad_seq: (audit.first_bad_seq as number | null) ?? null,
      reason: (audit.reason as string | null) ?? null,
      n_allow: Number(audit.n_allow ?? 0),
      n_deny: Number(audit.n_deny ?? 0),
    },
    policies: isObj(raw.policies) ? (raw.policies as Record<string, string>) : {},
  };
  return { bundle, warnings };
}
