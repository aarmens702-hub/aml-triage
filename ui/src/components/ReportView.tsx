import { Fragment, type ReactNode } from "react";
import type { Bundle, CitationCheck, Claim, Tx } from "../bundle";
import { money, pretty, shortDate } from "../format";
import { bankIds, useNameOf, type NameOf } from "../names";

interface Props {
  bundle: Bundle;
  onCite: (txId: number) => void;
  onAccount: (id: string) => void;
  selectedTx: number | null;
  /** inside a "Read the agents' full draft" disclosure: no heading of its own */
  nested?: boolean;
}

// [tx:ID] citations, full account ids (bank:acct…), bare 8-digit bank ids, and a small Markdown subset
const INLINE = /(\[tx:\d+\]|\b\d{3,}:acct[0-9a-f]{6,}\b|\b\d{8}\b(?![:.,]\d)|\*\*[^*]+\*\*|`[^`]+`|\*[^*\s][^*]*\*)/g;

interface Ctx {
  checks: Map<number, CitationCheck>;
  refNo: Map<number, number>;
  onCite: (id: number) => void;
  onAccount: (id: string) => void;
  selectedTx: number | null;
  nameOf: NameOf;
  /** an agent's bare bank id ("06140467") -> the one case account at that bank */
  banks: Map<string, string>;
}

/** Citation numbers in order of first use, as in a paper's reference list. */
function numberCitations(md: string): Map<number, number> {
  const out = new Map<number, number>();
  for (const m of md.matchAll(/\[tx:(\d+)\]/g)) {
    const id = Number(m[1]);
    if (!out.has(id)) out.set(id, out.size + 1);
  }
  return out;
}

function Inline({ text, ctx }: { text: string; ctx: Ctx }) {
  const parts = text.split(INLINE);
  return (
    <>
      {parts.map((p, i) => {
        const cite = /^\[tx:(\d+)\]$/.exec(p);
        if (cite) {
          const id = Number(cite[1]);
          const chk = ctx.checks.get(id);
          const status = chk?.status ?? "unchecked";
          const why = chk?.mismatches.map((m) => `${m.field}: cited ${m.cited}, record ${m.record}`).join("; ");
          return (
            <button key={i} type="button" className={`app-ref app-ref--${status}${ctx.selectedTx === id ? " app-ref--selected" : ""}`}
              onClick={() => ctx.onCite(id)}
              title={`[${ctx.refNo.get(id)}] tx ${id}: ${status === "pass" ? "matches the ledger" : status === "fail" ? `does not match the ledger (${why})` : "not checked"}`}>
              [{ctx.refNo.get(id)}]
            </button>
          );
        }
        if (/^\d{3,}:acct[0-9a-f]{6,}$/.test(p)) {
          return <button key={i} type="button" className="app-acct" title={p} onClick={() => ctx.onAccount(p)}>{ctx.nameOf(p)}</button>;
        }
        const bankAcct = /^\d{8}$/.test(p) ? ctx.banks.get(p) : undefined;
        if (bankAcct) {
          return <button key={i} type="button" className="app-acct" title={bankAcct} onClick={() => ctx.onAccount(bankAcct)}>{ctx.nameOf(bankAcct)}</button>;
        }
        if (p.startsWith("**") && p.endsWith("**")) return <strong key={i}>{p.slice(2, -2)}</strong>;
        if (p.startsWith("`") && p.endsWith("`")) return <code key={i}>{p.slice(1, -1)}</code>;
        if (p.length > 2 && p.startsWith("*") && p.endsWith("*")) return <em key={i}>{p.slice(1, -1)}</em>;
        return <Fragment key={i}>{p}</Fragment>;
      })}
    </>
  );
}

/** A paragraph that opens with a short label ("Receiver:", "Typology:") reads as a lead-in. */
function Para({ text, ctx }: { text: string; ctx: Ctx }) {
  const m = /^([A-Z][A-Za-z' -]{1,28}):\s+(.*)$/s.exec(text);
  if (m) return <p className="govuk-body"><strong>{m[1]}:</strong> <Inline text={m[2] ?? ""} ctx={ctx} /></p>;
  return <p className="govuk-body"><Inline text={text} ctx={ctx} /></p>;
}

/** A small Markdown subset (headings, paragraphs, lists, bold/italic/code, [tx:ID] cites). */
function Narrative({ md, ctx }: { md: string; ctx: Ctx }) {
  const blocks: ReactNode[] = [];
  let para: string[] = [];
  let list: string[] = [];
  const flush = () => {
    if (para.length) {
      blocks.push(<Para key={blocks.length} text={para.join(" ")} ctx={ctx} />);
      para = [];
    }
    if (list.length) {
      blocks.push(
        <ul key={blocks.length} className="govuk-list govuk-list--bullet">
          {list.map((li, i) => <li key={i}><Inline text={li} ctx={ctx} /></li>)}
        </ul>,
      );
      list = [];
    }
  };
  for (const raw of md.split("\n")) {
    const line = raw.trimEnd();
    const h = /^(#{1,4})\s+(.*)$/.exec(line);
    const li = /^\s*[-*]\s+(.*)$/.exec(line);
    if (!line.trim()) flush();
    else if (h) {
      flush();
      const level = Math.min(4, (h[1] ?? "#").length + 2);
      const Tag = `h${level}` as "h3" | "h4" | "h5" | "h6";
      blocks.push(<Tag key={blocks.length}><Inline text={h[2] ?? ""} ctx={ctx} /></Tag>);
    } else if (li) {
      if (para.length) flush();
      list.push(li[1] ?? "");
    } else if (list.length && /^\s+/.test(raw)) {
      list[list.length - 1] += " " + line.trim();
    } else {
      if (list.length) flush();
      para.push(line.trim());
    }
  }
  flush();
  return <div className="app-report">{blocks}</div>;
}

function ClaimNotes({ c }: { c: Claim }) {
  const notes = [];
  if (c.taint.includes("memo_text")) {
    notes.push(<span key="memo" className="app-error" title="at least one record this claim rests on carries memo text">rests on memo-derived evidence</span>);
  }
  if (c.kind === "judgement" || c.flag === "analyst_opinion" || c.taint.includes("writer_judgement")) {
    notes.push(<span key="op" className="app-secondary" title="the writer's judgement, not a checked fact">opinion</span>);
  }
  if (c.flag === "model_output" || c.taint.includes("model_output")) {
    notes.push(<span key="mo" className="app-secondary" title="a model's score, not evidence">model output</span>);
  }
  return notes.length ? <span style={{ display: "inline-flex", gap: 8 }}>{notes}</span> : <span className="app-secondary">–</span>;
}

/** Claims-first drafts (docs/claims.md): each typed claim's code check and the verifier's
 *  verdict, with code-computed taint. The claim text itself is in the narrative. */
function Claims({ claims, onCite }: { claims: Claim[]; onCite: (id: number) => void }) {
  const nPass = claims.filter((c) => c.status === "pass").length;
  return (
    <div className="app-table-wrap">
      <table className="govuk-table govuk-!-font-size-16">
        <caption className="govuk-table__caption govuk-table__caption--s">Claims: {nPass} of {claims.length} pass the code check</caption>
        <thead className="govuk-table__head">
          <tr className="govuk-table__row">
            {["#", "Kind", "Code check", "Verifier", "Notes", "Records"].map((h) => <th key={h} scope="col" className="govuk-table__header">{h}</th>)}
          </tr>
        </thead>
        <tbody className="govuk-table__body">
          {claims.map((c) => (
            <tr key={c.id} className={`govuk-table__row${c.status === "pass" ? "" : " govuk-table__row--error"}`}>
              <td className="govuk-table__cell">{c.id}</td>
              <td className="govuk-table__cell">{pretty(c.kind) || "–"}</td>
              <td className="govuk-table__cell">
                <span className={c.status === "pass" ? "" : "app-error"} title={c.issues.map(pretty).join(", ")}>
                  {c.status === "pass" ? "Pass" : pretty(c.status)}
                </span>
              </td>
              <td className="govuk-table__cell" title={c.verdict_reason ?? ""}>
                {c.verdict ? (
                  <span className={c.verdict === "unsupported" ? "app-error" : ""}>{pretty(c.verdict)}</span>
                ) : <span className="app-secondary">No verdict</span>}
                {c.verdict_reason ? <span className="app-secondary"> ({pretty(c.verdict_reason)})</span> : null}
              </td>
              <td className="govuk-table__cell"><ClaimNotes c={c} /></td>
              <td className="govuk-table__cell">
                {c.tx_ids.length ? c.tx_ids.map((t, i) => (
                  <span key={t}>{i ? ", " : ""}<button type="button" className="app-link-button" onClick={() => onCite(t)}>{t}</button></span>
                )) : <span className="app-secondary">–</span>}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function SourceRow({ n, id, t, chk, selected, onCite, nameOf }: {
  n: number; id: number; t: Tx | undefined; chk: CitationCheck | undefined; selected: boolean;
  onCite: (id: number) => void; nameOf: NameOf;
}) {
  const status = chk?.status ?? "unchecked";
  const cell = "govuk-table__cell";
  return (
    <tr className={`govuk-table__row${status === "fail" ? " govuk-table__row--error" : selected ? " govuk-table__row--selected" : ""}`}>
      <td className={cell}>[{n}]</td>
      <td className={cell}><button type="button" className="app-link-button" onClick={() => onCite(id)}>{id}</button></td>
      <td className={`${cell} app-nowrap`}>{shortDate(t?.timestamp)}</td>
      <td className={`${cell} app-nowrap`} title={`${t?.from ?? "?"} to ${t?.to ?? "?"}`}>{nameOf(t?.from)} to {nameOf(t?.to)}</td>
      <td className={`${cell} app-num`}>{t ? money(t.amount_paid, t.payment_currency) : ""}</td>
      <td className={cell}>{t?.payment_format ?? ""}</td>
      <td className={cell}>
        {status === "pass" ? "Matches"
          : status === "fail" ? (
            <strong className="app-error" title={chk?.mismatches.map((m) => `${m.field}: cited ${m.cited}, record ${m.record}`).join("\n")}>
              Wrong {chk?.mismatches.map((m) => (m.field ?? "field").replaceAll("_", " ")).join(", ") || "field"}
            </strong>
          ) : <span className="app-secondary">Not checked</span>}
      </td>
    </tr>
  );
}

export function ReportView({ bundle, onCite, onAccount, selectedTx, nested = false }: Props) {
  const nameOf = useNameOf();
  const checks = new Map(bundle.report.checks.map((c) => [c.tx_id, c]));
  const md = bundle.report.narrative_md ?? "";
  const refNo = numberCitations(md);
  // checks the narrative does not cite (older bundles) go after the numbered ones
  for (const c of bundle.report.checks) if (!refNo.has(c.tx_id)) refNo.set(c.tx_id, refNo.size + 1);
  const txById = new Map(bundle.graph.transactions.map((t) => [t.tx_id, t]));
  const v = bundle.report.verifier;
  const ctx: Ctx = { checks, refNo, onCite, onAccount, selectedTx, nameOf, banks: bankIds(bundle) };
  return (
    <>
      {nested ? null : <h2 className="govuk-heading-l govuk-!-margin-top-6">Agents' draft</h2>}
      {v.n_fail ? (
        <div className="govuk-warning-text">
          <span className="govuk-warning-text__icon" aria-hidden="true">!</span>
          <strong className="govuk-warning-text__text">
            <span className="govuk-visually-hidden">Warning</span>
            {v.n_fail} citation{v.n_fail === 1 ? " does" : "s do"} not match the ledger.
          </strong>
        </div>
      ) : null}
      {md ? <Narrative md={md} ctx={ctx} /> : <p className="govuk-body app-secondary">No narrative in this case file.</p>}
      {bundle.report.claims?.length ? <Claims claims={bundle.report.claims} onCite={onCite} /> : null}
      {refNo.size ? (
        <details className="govuk-details">
          <summary className="govuk-details__summary">
            <span className="govuk-details__summary-text">Sources ({refNo.size} payments)</span>
          </summary>
          <div className="govuk-details__text">
            <div className="app-table-wrap">
              <table className="govuk-table govuk-!-font-size-16">
                <thead className="govuk-table__head">
                  <tr className="govuk-table__row">
                    {["Ref", "Payment", "Date", "Accounts", "Amount", "Method", "Ledger check"].map((h) => (
                      <th key={h} scope="col" className={`govuk-table__header${h === "Amount" ? " app-num" : ""}`}>{h}</th>
                    ))}
                  </tr>
                </thead>
                <tbody className="govuk-table__body">
                  {[...refNo].map(([id, n]) => (
                    <SourceRow key={id} n={n} id={id} t={txById.get(id)} chk={checks.get(id)}
                      selected={selectedTx === id} onCite={onCite} nameOf={nameOf} />
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        </details>
      ) : null}
    </>
  );
}
