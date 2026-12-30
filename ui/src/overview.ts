import { dedupeIssues, type Bundle, type Duty, type OpenIssue, type Recommendation, type Tx } from "./bundle";
import { amountText, ccy, pretty, rankUsd, topShare } from "./format";
import type { NameOf } from "./names";

/** The case page's first screen as data: what happened, what stands out, what needs the
 *  analyst's judgement and which reports are owed. Every line is built by code from the ledger
 *  and the checks; agent wording only ever appears folded and marked as an agent's. */

/** A line of text with bold parts. */
export type Seg = string | { b: string };
export type Line = Seg[];
export const lineText = (l: Line): string => l.map((s) => (typeof s === "string" ? s : s.b)).join("");

export interface FlowRow { from: string; to: string; label: string; isAlert: boolean }
export interface JudgementItem { line: Line; fold?: { title: string; items: string[] } }
export interface Owed {
  status: "checked" | "not_run";
  /** the alert parties' duties, one line per party and report type */
  lines: Line[];
  /** alert-party duties beyond the ones listed (the list is capped) */
  more: number;
  /** other case accounts' duties (never part of the decision); null when unknown */
  other: number | null;
}
export interface Overview {
  /** a live run that has not finished: findings are not shown yet */
  pending: boolean;
  recommendation: Recommendation;
  flows: FlowRow[];
  moreAccounts: number;
  standouts: Line[];
  judgement: JudgementItem[];
  /** null while pending */
  owed: Owed | null;
}

interface Flow {
  from: string;
  to: string;
  currency: string | null;
  method: string;
  n: number;
  total: number;
  first: string;
  last: string;
  isAlert: boolean;
}

const minutesApart = (a: string, b: string) =>
  Math.abs(Date.parse(a.replace(" ", "T")) - Date.parse(b.replace(" ", "T"))) / 60000;

/** "ACH" stays in capitals; the other payment formats read as ordinary words. */
const methodWord = (m: string | null): string => (!m ? "" : m.toUpperCase() === "ACH" ? "ACH" : m.toLowerCase());

/** Payments grouped by payer, payee, currency and method. The alert is its own flow. */
function groupFlows(txs: Tx[]): Flow[] {
  const by = new Map<string, Flow>();
  for (const t of txs) {
    if (!t.from || !t.to) continue;
    const method = methodWord(t.payment_format);
    const key = t.is_alert ? `alert:${t.tx_id}` : `${t.from}|${t.to}|${t.payment_currency}|${method}`;
    const ts = t.timestamp ?? "";
    const f = by.get(key) ?? { from: t.from, to: t.to, currency: t.payment_currency, method, n: 0, total: 0, first: ts, last: ts, isAlert: t.is_alert };
    f.n += 1;
    f.total += t.amount_paid ?? 0;
    if (ts && ts < f.first) f.first = ts;
    if (ts > f.last) f.last = ts;
    by.set(key, f);
  }
  return [...by.values()];
}

/** A total for a summary line: whole units for large sums, enough decimals that a small one
 *  (bitcoin) never shows as zero. */
export function totalText(v: number, currency: string | null): string {
  const code = ccy(currency);
  const digits = Math.abs(v) >= 1000 ? 0 : code === "BTC" ? 4 : 2;
  return `${code} ${v.toLocaleString("en-US", { maximumFractionDigits: digits, minimumFractionDigits: digits === 2 ? 2 : 0 })}`.trim();
}

const payments = (f: Flow) => `${f.n} ${f.method ? `${f.method} ` : ""}payment${f.n === 1 ? "" : "s"}`;
const flowLabel = (f: Flow) => `${totalText(f.total, f.currency)} · ${payments(f)}`;
const byWeight = (x: Flow, y: Flow) => rankUsd(y.total, y.currency) - rankUsd(x.total, x.currency) || y.n - x.n;

function moneyPicture(bundle: Bundle, flows: Flow[]): { rows: FlowRow[]; more: number } {
  const a = bundle.case.alert;
  const alert = flows.find((f) => f.isAlert);
  // self-transfers (reinvestment, currency moves) are left to "What stands out"
  const other = flows.filter((f) => !f.isAlert && f.from !== f.to);
  const into = other.filter((f) => f.to === a.from_account && f.from !== a.to_account).sort(byWeight).slice(0, 1);
  const fromSender = other.filter((f) => f.from === a.from_account && f.to !== a.to_account).sort(byWeight).slice(0, 2);
  const fromReceiver = other.filter((f) => f.from === a.to_account).sort(byWeight).slice(0, 3);
  const rows: FlowRow[] = [
    ...into.map((f) => ({ from: f.from, to: f.to, label: flowLabel(f), isAlert: false })),
    ...(alert ? [{ from: alert.from, to: alert.to, label: `${amountText(a.amount, a.currency)} · this payment`, isAlert: true }] : []),
    ...[...fromSender, ...fromReceiver].map((f) => ({ from: f.from, to: f.to, label: flowLabel(f), isAlert: false })),
  ];
  const accounts = new Set(bundle.graph.transactions.flatMap((t) => [t.from, t.to]).filter(Boolean));
  const shown = new Set(rows.flatMap((r) => [r.from, r.to]));
  return { rows, more: Math.max(0, accounts.size - shown.size) };
}

/** Ledger facts worth a look, at most four. Each rule speaks only when its fact is true. */
function standouts(bundle: Bundle, nameOf: NameOf, flows: Flow[]): Line[] {
  const a = bundle.case.alert;
  const at = a.timestamp ?? "";
  const parties = new Set([a.from_account, a.to_account]);
  const txs = bundle.graph.transactions;
  const out: Line[] = [];

  const big = flows.filter((f) => !f.isAlert && f.from !== f.to && (parties.has(f.from) || parties.has(f.to))).sort(byWeight)[0];
  if (big && rankUsd(big.total, big.currency) > rankUsd(a.amount, a.currency)) {
    const days = Math.round(minutesApart(big.first, big.last) / 1440);
    const span = big.n === 1 ? "" : days >= 1 ? ` over ${days} day${days === 1 ? "" : "s"}` : " in one day";
    out.push([`${nameOf(big.from)} paid ${nameOf(big.to)} `, { b: totalText(big.total, big.currency) }, ` in ${payments(big)}${span}, before this payment`]);
  }

  const conv = txs.find((t) => !t.is_alert && t.payment_currency && t.receiving_currency && t.payment_currency !== t.receiving_currency
    && (parties.has(t.from) || parties.has(t.to)) && at && t.timestamp && minutesApart(t.timestamp, at) <= 60);
  if (conv) {
    const gap = Math.round(minutesApart(conv.timestamp ?? at, at));
    const when = gap === 0 ? "in the same minute as this payment" : `${gap} minutes from this payment`;
    const who = conv.from === conv.to ? `${nameOf(conv.from)} converted` : `${nameOf(conv.from)} paid ${nameOf(conv.to)},`;
    out.push([`${who} ${amountText(conv.amount_paid, conv.payment_currency)} into ${amountText(conv.amount_received, conv.receiving_currency)} ${when}`]);
  }

  const dayBefore = (t: Tx) => !!at && !!t.timestamp && t.timestamp <= at && minutesApart(t.timestamp, at) <= 1440;
  const payees = new Set(txs.filter((t) => t.from === a.from_account && t.to !== a.from_account && t.to !== a.to_account && dayBefore(t)).map((t) => t.to));
  const payers = new Set(txs.filter((t) => t.to === a.to_account && t.from !== a.to_account && t.from !== a.from_account && dayBefore(t)).map((t) => t.from));
  if (payees.size >= 3) out.push([`${nameOf(a.from_account)} paid ${payees.size} other accounts in the 24 hours before this payment`]);
  else if (payers.size >= 3) out.push([`${nameOf(a.to_account)} was paid by ${payers.size} other accounts in the 24 hours before this payment`]);

  const p = bundle.case.triage.percentile;
  if (p == null) out.push(["Model risk: not recorded, so treated as the top 10% of alerts"]);
  else if (p >= 90) out.push([`Model risk: ${topShare(p).toLowerCase()} of all alerts`]);
  return out.slice(0, 4);
}

type IssueSource = "checker" | "verifier" | "vendor" | "other";

/** Who raised an open issue. Recorded runs leave `raised_by` empty and prefix the text instead. */
export function issueSource(i: OpenIssue): IssueSource {
  const by = (i.raised_by ?? "").toLowerCase();
  const text = i.text.toLowerCase();
  if (by.includes("vendor") || text.startsWith("vendor_screening")) return "vendor";
  if (by.includes("verifier") || text.startsWith("verifier:")) return "verifier";
  if (by.includes("check") || text.startsWith("citation check") || text.startsWith("check:")) return "checker";
  return "other";
}

const TYPOLOGY_ISSUE = /^verifier: an independent re-check judged the typology/i;
const named = (t: string | null) => (t && t !== "none" && t !== "unsure" ? pretty(t) : null);
const issueBody = (t: string) => t.replace(/^(citation check|verifier|check):\s*/i, "");
const plural = (n: number, one: string, many = `${one}s`) => `${n.toLocaleString("en-US")} ${n === 1 ? one : many}`;

const JUDGEMENT_TEXT: Record<string, (n: string) => string> = {
  window_straddle: (n) => `${n}: possible structuring, where one party's payments totalling $10,000 or more within 24 hours are split across reporting windows`,
  exemption_relied_on: (n) => `${n}: a reporting exemption the rules relied on needs checking`,
  directive_high_risk: (n) => `${n}: a payment involves a high-risk country under a ministerial directive`,
};

function judgement(bundle: Bundle, nameOf: NameOf): JudgementItem[] {
  const c = bundle.case;
  const t = c.typology;
  const out: JudgementItem[] = [];
  const agents = named(t.name);
  const recheck = named(t.verifier_name);
  if (t.verifier_agrees === false) {
    if (agents && recheck) out.push({ line: ["Agents disagree on the pattern: ", { b: agents }, " or ", { b: recheck }, " (blind re-check)"] });
    else if (agents) out.push({ line: ["The blind re-check could not confirm the pattern the agents named: ", { b: agents }] });
    else if (recheck) out.push({ line: ["The agents could not name a pattern; the blind re-check says ", { b: recheck }] });
  }

  const issues = dedupeIssues(c.open_issues).filter((i) => !TYPOLOGY_ISSUE.test(i.text));
  const bySource = (s: IssueSource) => issues.filter((i) => issueSource(i) === s);
  const checker = bySource("checker");
  if (checker.length) {
    out.push({ line: [`The citation checker found ${plural(checker.length, "problem")} in the draft`], fold: { title: "What the checker found", items: checker.map((i) => issueBody(i.text)) } });
  }
  const verifier = [...bySource("verifier"), ...bySource("other")];
  if (verifier.length) {
    out.push({ line: [`The verifier raised ${plural(verifier.length, "issue")}`], fold: { title: "The verifier's own words", items: verifier.map((i) => issueBody(i.text)) } });
  }

  const o = c.obligations;
  if (o && !o.duties_checked) out.push({ line: ["The reporting-duty check did not run, so duties are unknown"] });
  if (o?.duties_checked && o.needs_human_count) {
    // newer case files count the alert's parties apart from the rest of the case
    const split = o.case_set_needs_human != null;
    const kinds = (o.needs_human ?? []).map((g) => g.kind ?? "").filter(Boolean);
    const n = plural(o.needs_human_count, "judgement item");
    const f = kinds.length === 1 ? JUDGEMENT_TEXT[kinds[0] as string] : undefined;
    const who = split ? `${n} for the sender or receiver` : `${n} across the case`;
    const text = f ? f(who) : who;
    out.push({ line: [split ? text : `${text}. This older case file does not say which involve the sender or receiver`] });
  }

  for (const r of c.vendor_screening?.results ?? []) {
    if (r.hit) out.push({ line: ["Sanctions or PEP screening matched ", { b: nameOf(r.account) }] });
  }
  if (!c.vendor_screening?.results.some((r) => r.hit) && bySource("vendor").length) {
    out.push({ line: ["Sanctions or PEP screening matched a party to the case"] });
  }
  return out;
}

const REPORT_NAME: Record<string, string> = {
  LCTR: "large cash report",
  LVCTR: "large virtual currency report",
  EFTR: "electronic funds transfer report",
};

const dayText = (d: string) => {
  const x = new Date(`${d}T00:00:00`);
  return Number.isNaN(x.getTime()) ? d : x.toLocaleString("en-GB", { day: "numeric", month: "short", year: "numeric" });
};

/** "16 Sept 2022" or, across days of one month, "16 to 23 Sept 2022". */
function dueRange(first: string, last: string): string {
  if (first === last) return dayText(first);
  if (first.slice(0, 7) === last.slice(0, 7)) return `${Number(first.slice(8, 10))} to ${dayText(last)}`;
  return `${dayText(first)} to ${dayText(last)}`;
}

function reportsOwed(bundle: Bundle, nameOf: NameOf): Owed {
  const o = bundle.case.obligations;
  if (!o?.duties_checked) return { status: "not_run", lines: [], more: 0, other: null };
  const groups = new Map<string, Duty[]>();
  for (const d of o.duties ?? []) {
    if (!d.alert_party) continue;
    const k = `${d.party}|${d.duty}`;
    groups.set(k, [...(groups.get(k) ?? []), d]);
  }
  let listed = 0;
  const lines: Line[] = [...groups.values()].map((ds) => {
    listed += ds.length;
    const d0 = ds[0] as Duty;
    const totals = [...new Set(ds.map((d) => d.total_cad).filter((v): v is number => v != null))].sort((x, y) => x - y);
    const total = totals.length === 1 ? `CAD ${totalText(totals[0] as number, null)}${ds.length > 1 ? " each" : ""}`
      : totals.length ? `CAD ${totalText(totals[0] as number, null)} to ${totalText(totals[totals.length - 1] as number, null)}` : "";
    const due = ds.map((d) => d.deadline).filter((v): v is string => !!v).sort();
    const when = due.length ? `due ${dueRange(due[0] as string, due[due.length - 1] as string)}` : "";
    const name = REPORT_NAME[d0.duty ?? ""] ?? d0.duty ?? "report";
    return [{ b: nameOf(d0.party) }, `: ${ds.length} ${name}${ds.length === 1 ? "" : "s"} (${d0.duty}), ${[total, when].filter(Boolean).join(", ")}`];
  });
  // older case files: open_duties counts the whole case; n_alert_party_duties is the parties' share
  const parties = o.n_alert_party_duties ?? (o.case_set_open_duties != null ? (o.open_duties ?? listed) : listed);
  const other = o.case_set_open_duties ?? (o.open_duties != null ? Math.max(0, o.open_duties - parties) : null);
  return { status: "checked", lines, more: Math.max(0, parties - listed), other };
}

export function buildOverview(bundle: Bundle, nameOf: NameOf, opts: { pending?: boolean } = {}): Overview {
  const flows = groupFlows(bundle.graph.transactions);
  const picture = moneyPicture(bundle, flows);
  const pending = !!opts.pending;
  return {
    pending,
    recommendation: bundle.case.recommendation,
    flows: picture.rows,
    moreAccounts: picture.more,
    standouts: pending ? [] : standouts(bundle, nameOf, flows),
    judgement: pending ? [] : judgement(bundle, nameOf),
    owed: pending ? null : reportsOwed(bundle, nameOf),
  };
}
