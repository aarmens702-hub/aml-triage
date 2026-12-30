import type { MouseEvent, ReactNode } from "react";
import { dedupeIssues, type Bundle, type Duty, type Tx } from "../bundle";
import { REC_LABEL, amountText, ccy, pretty, rankUsd, topShare } from "../format";
import { useNameOf, type NameOf } from "../names";

/** The case page's first screen: what happened, what stands out, what needs the analyst's
 *  judgement and which reports are owed. Every line is built by code from the ledger and the
 *  checks, never from agent prose; the agents' draft is one click below. */

interface Flow {
  from: string;
  to: string;
  currency: string | null;
  n: number;
  total: number;
  methods: string[];
  first: string | null;
  last: string | null;
  isAlert: boolean;
}

const ts = (t: Tx) => t.timestamp ?? "";
const minutes = (a: string, b: string) => Math.abs(Date.parse(a.replace(" ", "T")) - Date.parse(b.replace(" ", "T"))) / 60000;

/** Payments grouped by payer, payee and currency. The alert stays its own flow. */
function flows(txs: Tx[]): Flow[] {
  const by = new Map<string, Flow>();
  for (const t of txs) {
    if (!t.from || !t.to) continue;
    const key = t.is_alert ? `alert:${t.tx_id}` : `${t.from}|${t.to}|${t.payment_currency}`;
    const f = by.get(key) ?? { from: t.from, to: t.to, currency: t.payment_currency, n: 0, total: 0, methods: [], first: null, last: null, isAlert: t.is_alert };
    f.n += 1;
    f.total += t.amount_paid ?? 0;
    const m = (t.payment_format ?? "").toLowerCase();
    if (m && !f.methods.includes(m)) f.methods.push(m);
    if (!f.first || ts(t) < f.first) f.first = ts(t);
    if (!f.last || ts(t) > f.last) f.last = ts(t);
    by.set(key, f);
  }
  return [...by.values()];
}

const whole = (v: number, currency: string | null) =>
  `${ccy(currency)} ${Math.round(v).toLocaleString("en-US")}`.trim();

function flowLabel(f: Flow): string {
  const kind = f.methods.length === 1 ? `${f.methods[0]} ` : "";
  const how = f.methods.length > 1 ? ` (${f.methods.join(", ")})` : "";
  return `${whole(f.total, f.currency)} · ${f.n} ${kind}payment${f.n === 1 ? "" : "s"}${how}`;
}

const byWeight = (x: Flow, y: Flow) => rankUsd(y.total, y.currency) - rankUsd(x.total, x.currency) || y.n - x.n;

/** The alert in the middle, money into the sender above it, money out of both parties below. */
function FlowPicture({ bundle, nameOf, all }: { bundle: Bundle; nameOf: NameOf; all: Flow[] }) {
  const a = bundle.case.alert;
  const alert = all.find((f) => f.isAlert);
  // self-transfers (reinvestment, currency moves) are left to "What stands out"
  const other = all.filter((f) => !f.isAlert && f.from !== f.to);
  const into = other.filter((f) => f.to === a.from_account && f.from !== a.to_account).sort(byWeight).slice(0, 1);
  const fromSender = other.filter((f) => f.from === a.from_account && f.to !== a.to_account).sort(byWeight).slice(0, 2);
  const fromReceiver = other.filter((f) => f.from === a.to_account).sort(byWeight).slice(0, 3);
  const rows: { f: Flow; label: string }[] = [
    ...into.map((f) => ({ f, label: flowLabel(f) })),
    ...(alert ? [{ f: alert, label: `${amountText(a.amount, a.currency)} · this payment` }] : []),
    ...fromSender.map((f) => ({ f, label: flowLabel(f) })),
    ...fromReceiver.map((f) => ({ f, label: flowLabel(f) })),
  ];
  const accounts = new Set(bundle.graph.transactions.flatMap((t) => [t.from, t.to]).filter(Boolean));
  const more = accounts.size - new Set(rows.flatMap((r) => [r.f.from, r.f.to])).size;
  return (
    <figure className="app-flow" aria-label="How the money moved">
      <ol className="app-flow__rows">
        {rows.map(({ f, label }, i) => (
          <li key={i} className={`app-flow__row${f.isAlert ? " app-flow__row--alert" : ""}`}>
            <span className="app-flow__acct" title={f.from}>{nameOf(f.from)}</span>
            <span className="app-flow__arrow"><span className="app-flow__label">{label}</span></span>
            <span className="app-flow__acct" title={f.to}>{nameOf(f.to)}</span>
          </li>
        ))}
      </ol>
      {more > 0 ? <figcaption className="govuk-body-s app-secondary">{more} more accounts are in the full money flow below.</figcaption> : null}
    </figure>
  );
}

/** Ledger facts worth a look, at most four. Each rule only speaks when its fact is true. */
function standouts(bundle: Bundle, nameOf: NameOf, all: Flow[]): ReactNode[] {
  const a = bundle.case.alert;
  const at = a.timestamp ?? "";
  const parties = new Set([a.from_account, a.to_account]);
  const out: ReactNode[] = [];

  const big = all.filter((f) => !f.isAlert && f.from !== f.to && (parties.has(f.from) || parties.has(f.to))).sort(byWeight)[0];
  if (big && rankUsd(big.total, big.currency) > rankUsd(a.amount, a.currency)) {
    const days = big.first && big.last ? Math.round(minutes(big.first, big.last) / 1440) : 0;
    const span = big.n === 1 ? "" : days >= 1 ? ` over ${days} day${days === 1 ? "" : "s"}` : " in one day";
    const kind = big.methods.length === 1 ? `${big.methods[0]} ` : "";
    const how = big.methods.length > 1 ? ` (${big.methods.join(", ")})` : "";
    out.push(<>{nameOf(big.from)} paid {nameOf(big.to)} <strong>{whole(big.total, big.currency)}</strong> in {big.n} {kind}payment{big.n === 1 ? "" : "s"}{how}{span}, before this payment</>);
  }

  const conv = bundle.graph.transactions.find((t) => !t.is_alert && t.payment_currency && t.receiving_currency
    && t.payment_currency !== t.receiving_currency && (parties.has(t.from) || parties.has(t.to)) && at && t.timestamp && minutes(t.timestamp, at) <= 60);
  if (conv) {
    const gap = Math.round(minutes(conv.timestamp ?? at, at));
    const when = gap === 0 ? "in the same minute as this payment" : `${gap} minutes from this payment`;
    const who = conv.from === conv.to ? `${nameOf(conv.from)} converted` : `${nameOf(conv.from)} paid ${nameOf(conv.to)},`;
    out.push(<>{who} {amountText(conv.amount_paid, conv.payment_currency)} into {amountText(conv.amount_received, conv.receiving_currency)} {when}</>);
  }

  const dayBefore = (t: Tx) => at && t.timestamp && t.timestamp <= at && minutes(t.timestamp, at) <= 1440;
  const payees = new Set(bundle.graph.transactions.filter((t) => t.from === a.from_account && t.to !== t.from && dayBefore(t)).map((t) => t.to));
  const payers = new Set(bundle.graph.transactions.filter((t) => t.to === a.to_account && t.from !== t.to && dayBefore(t)).map((t) => t.from));
  if (payees.size >= 3) out.push(<>Sender paid {payees.size} different accounts in the 24 hours before this payment</>);
  else if (payers.size >= 3) out.push(<>Receiver was paid by {payers.size} different accounts in the 24 hours before this payment</>);

  const p = bundle.case.triage.percentile;
  if (p != null && p >= 90) out.push(<>Model risk: {topShare(p).toLowerCase()} of all alerts</>);
  return out.slice(0, 4);
}

const TYPOLOGY_ISSUE = /^verifier: an independent re-check judged the typology/i;

const JUDGEMENT_TEXT: Record<string, (n: number, nTx: number) => string> = {
  window_straddle: (n, nTx) => `${n} possible structuring pattern${n === 1 ? "" : "s"}: payments of $10,000 or more split across reporting windows (${nTx} payments)`,
  exemption_relied_on: (n) => `${n} reporting exemption${n === 1 ? "" : "s"} the rules relied on need checking`,
  directive_high_risk: (n, nTx) => `${nTx} payment${nTx === 1 ? "" : "s"} involve a high-risk country under a ministerial directive (${n} group${n === 1 ? "" : "s"})`,
};

function judgementItems(bundle: Bundle, nameOf: NameOf): ReactNode[] {
  const c = bundle.case;
  const t = c.typology;
  const out: ReactNode[] = [];
  const named = t.name && t.name !== "none" && t.name !== "unsure" ? pretty(t.name) : null;
  const rechk = t.verifier_name && t.verifier_name !== "none" && t.verifier_name !== "unsure" ? pretty(t.verifier_name) : null;
  if (t.verifier_agrees === false) {
    if (named && rechk) out.push(<>Agents disagree on the pattern: <strong>{named}</strong> or <strong>{rechk}</strong> (blind re-check)</>);
    else if (named) out.push(<>The blind re-check could not confirm the pattern the agents named: <strong>{named}</strong></>);
    else if (rechk) out.push(<>The agents could not name a pattern; the blind re-check says <strong>{rechk}</strong></>);
  }
  const problems = dedupeIssues(c.open_issues).filter((i) => !TYPOLOGY_ISSUE.test(i.text));
  if (problems.length) {
    out.push(
      <details className="govuk-details govuk-!-margin-bottom-0">
        <summary className="govuk-details__summary">
          <span className="govuk-details__summary-text">The checks found {problems.length} problem{problems.length === 1 ? "" : "s"} in the draft</span>
        </summary>
        <div className="govuk-details__text">
          <ul className="govuk-list govuk-list--bullet">{problems.map((i) => <li key={i.id}>{i.text.replace(/^[a-z ]+:\s*/i, "")}</li>)}</ul>
        </div>
      </details>,
    );
  }
  const o = c.obligations;
  if (o && !o.duties_checked) out.push(<>The reporting-duty check did not run, so duties are unknown</>);
  for (const g of o?.needs_human ?? []) {
    const f = JUDGEMENT_TEXT[g.kind ?? ""];
    out.push(<>{f ? f(g.n_items, g.n_tx) : `${g.n_items} ${pretty(g.kind)} item${g.n_items === 1 ? "" : "s"}`}</>);
  }
  for (const r of c.vendor_screening?.results ?? []) {
    if (r.hit) out.push(<>Sanctions or PEP screening matched <strong>{nameOf(r.account)}</strong></>);
  }
  return out;
}

const REPORT_NAME: Record<string, string> = {
  LCTR: "large cash report",
  LVCTR: "large virtual currency report",
  EFTR: "electronic funds transfer report",
};

const dueDay = (d: string | null) => {
  if (!d) return "";
  const x = new Date(`${d}T00:00:00`);
  return Number.isNaN(x.getTime()) ? d : x.toLocaleString("en-GB", { day: "numeric", month: "short", year: "numeric" });
};

/** "16 Sept 2022" or, across days of one month, "16 to 23 Sept 2022". */
function dueRange(first: string, last: string): string {
  if (first === last) return dueDay(first);
  if (first.slice(0, 7) === last.slice(0, 7)) return `${Number(first.slice(8, 10))} to ${dueDay(last)}`;
  return `${dueDay(first)} to ${dueDay(last)}`;
}

function reportsOwed(bundle: Bundle, nameOf: NameOf): { lines: ReactNode[]; more: number; other: number | null } {
  const o = bundle.case.obligations;
  if (!o?.duties_checked) return { lines: [], more: 0, other: null };
  const groups = new Map<string, Duty[]>();
  for (const d of o.duties ?? []) {
    if (!d.alert_party) continue;
    const k = `${d.party}|${d.duty}`;
    groups.set(k, [...(groups.get(k) ?? []), d]);
  }
  let shown = 0;
  const lines = [...groups.values()].map((ds) => {
    shown += ds.length;
    const d0 = ds[0] as Duty;
    const totals = [...new Set(ds.map((d) => d.total_cad).filter((v): v is number => v != null))].sort((x, y) => x - y);
    const total = totals.length === 1 ? `CAD ${whole(totals[0] as number, null)}${ds.length > 1 ? " each" : ""}`
      : totals.length ? `CAD ${whole(totals[0] as number, null)} to ${whole(totals[totals.length - 1] as number, null)}` : "";
    const due = ds.map((d) => d.deadline).filter((v): v is string => !!v).sort();
    const when = due.length ? `due ${dueRange(due[0] as string, due[due.length - 1] as string)}` : "";
    const name = REPORT_NAME[d0.duty ?? ""] ?? `${d0.duty ?? "report"}`;
    return <><strong>{nameOf(d0.party)}</strong>: {ds.length} {name}{ds.length === 1 ? "" : "s"} ({d0.duty}), {[total, when].filter(Boolean).join(", ")}</>;
  });
  const owed = o.open_duties ?? shown;
  return { lines, more: Math.max(0, owed - shown), other: o.case_set_open_duties ?? null };
}

export function CaseOverview({ bundle }: { bundle: Bundle }) {
  const nameOf = useNameOf();
  const c = bundle.case;
  const all = flows(bundle.graph.transactions);
  const stand = standouts(bundle, nameOf, all);
  const judge = judgementItems(bundle, nameOf);
  const owed = reportsOwed(bundle, nameOf);
  const jump = (id: string) => (e: MouseEvent) => { e.preventDefault(); document.getElementById(id)?.scrollIntoView({ behavior: "smooth" }); };
  return (
    <>
      <p className="govuk-body-l govuk-!-margin-bottom-4">
        Agents recommend: <strong>{REC_LABEL[c.recommendation]}</strong>
        {judge.length ? <>
          <span className="app-secondary"> · </span>
          <a className="govuk-link" href="#needs-judgement" onClick={jump("needs-judgement")}>
            {judge.length} thing{judge.length === 1 ? "" : "s"} need{judge.length === 1 ? "s" : ""} your judgement
          </a>
        </> : null}
      </p>

      <FlowPicture bundle={bundle} nameOf={nameOf} all={all} />

      {stand.length ? (
        <>
          <h2 className="govuk-heading-m">What stands out</h2>
          <ul className="govuk-list govuk-list--bullet">{stand.map((s, i) => <li key={i}>{s}</li>)}</ul>
        </>
      ) : null}

      <h2 className="govuk-heading-m" id="needs-judgement">Needs your judgement</h2>
      {judge.length
        ? <ul className="govuk-list govuk-list--bullet">{judge.map((s, i) => <li key={i}>{s}</li>)}</ul>
        : <p className="govuk-body">Nothing. The checks and the blind re-check found no open question.</p>}

      {c.obligations ? (
        <>
          <h2 className="govuk-heading-m">Reports owed</h2>
          {!c.obligations.duties_checked ? <p className="govuk-body">Unknown: the reporting-duty check did not run.</p>
            : owed.lines.length || owed.more ? (
              <ul className="govuk-list govuk-list--bullet">
                {owed.lines.map((l, i) => <li key={i}>{l}</li>)}
                {owed.more ? <li>{owed.more} {owed.lines.length ? "more " : ""}owed by the sender or receiver, listed under every reporting duty below</li> : null}
              </ul>
            ) : <p className="govuk-body">None for the alert's sender or receiver.</p>}
          {owed.other ? <p className="govuk-body-s app-secondary">Other accounts in the case owe {owed.other} routine reports. They are not part of this decision.</p> : null}
        </>
      ) : null}
    </>
  );
}
