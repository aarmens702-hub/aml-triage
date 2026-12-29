import { Fragment, type ReactNode } from "react";
import type { Bundle, CitationCheck, Claim, Tx } from "../bundle";
import { money, pretty, shortAcct } from "../format";

interface Props {
  bundle: Bundle;
  onCite: (txId: number) => void;
  onAccount: (id: string) => void;
  selectedTx: number | null;
}

// [tx:ID] citations, full account ids (bank:acct…), and a small Markdown subset
const INLINE = /(\[tx:\d+\]|\b\d{3,}:acct[0-9a-f]{6,}\b|\*\*[^*]+\*\*|`[^`]+`|\*[^*\s][^*]*\*)/g;

interface Ctx {
  checks: Map<number, CitationCheck>;
  refNo: Map<number, number>;
  onCite: (id: number) => void;
  onAccount: (id: string) => void;
  selectedTx: number | null;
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
            <button key={i} className={`ref ref-${status}${ctx.selectedTx === id ? " ref-sel" : ""}`}
              onClick={() => ctx.onCite(id)}
              title={`[${ctx.refNo.get(id)}] tx ${id}: ${status === "pass" ? "matches the ledger" : status === "fail" ? `does not match the ledger (${why})` : "not checked"}`}>
              [{ctx.refNo.get(id)}]
            </button>
          );
        }
        if (/^\d{3,}:acct[0-9a-f]{6,}$/.test(p)) {
          return <button key={i} className="acct" title={p} onClick={() => ctx.onAccount(p)}>{shortAcct(p)}</button>;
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
  if (m) return <p><span className="lead">{m[1]}:</span> <Inline text={m[2] ?? ""} ctx={ctx} /></p>;
  return <p><Inline text={text} ctx={ctx} /></p>;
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
        <ul key={blocks.length}>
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
  return <div className="doc">{blocks}</div>;
}

function ClaimNotes({ c }: { c: Claim }) {
  const notes = [];
  if (c.taint.includes("memo_text")) {
    notes.push(<span key="memo" className="warn" title="at least one record this claim rests on carries memo text">rests on memo-derived evidence</span>);
  }
  if (c.kind === "judgement" || c.flag === "analyst_opinion" || c.taint.includes("writer_judgement")) {
    notes.push(<span key="op" className="muted" title="the writer's judgement, not a checked fact">opinion</span>);
  }
  if (c.flag === "model_output" || c.taint.includes("model_output")) {
    notes.push(<span key="mo" className="muted" title="a model's score, not evidence">model output</span>);
  }
  return notes.length ? <span style={{ display: "inline-flex", gap: 8 }}>{notes}</span> : <span className="muted">–</span>;
}

/** Claims-first drafts (docs/claims.md): each typed claim's code check and the verifier's
 *  verdict, with code-computed taint. The claim text itself is in the narrative. */
function Claims({ claims, onCite }: { claims: Claim[]; onCite: (id: number) => void }) {
  const nPass = claims.filter((c) => c.status === "pass").length;
  return (
    <>
      <div className="sources-h">Claims <span className="muted" style={{ fontWeight: 400 }}>{nPass} of {claims.length} pass the code check</span></div>
      <div className="table-wrap">
        <table className="table claims">
          <thead>
            <tr><th>#</th><th>Kind</th><th>Code check</th><th>Verifier</th><th>Notes</th><th>Records</th></tr>
          </thead>
          <tbody>
            {claims.map((c) => (
              <tr key={c.id} className={c.status === "pass" ? "" : "row-bad"}>
                <td className="mono">{c.id}</td>
                <td>{pretty(c.kind) || "–"}</td>
                <td>
                  <span className={c.status === "pass" ? "ok" : "bad"} title={c.issues.map(pretty).join(", ")}>
                    {c.status === "pass" ? "✓ pass" : `✗ ${pretty(c.status)}`}
                  </span>
                </td>
                <td className="small" title={c.verdict_reason ?? ""}>
                  {c.verdict ? (
                    <span className={c.verdict === "supported" ? "ok" : c.verdict === "unsupported" ? "bad" : "warn"}>
                      {pretty(c.verdict)}
                    </span>
                  ) : <span className="muted">no verdict</span>}
                  {c.verdict_reason ? <span className="muted"> ({pretty(c.verdict_reason)})</span> : null}
                </td>
                <td><ClaimNotes c={c} /></td>
                <td className="small">
                  {c.tx_ids.length ? c.tx_ids.map((t, i) => (
                    <span key={t}>{i ? " " : ""}<button className="linkish mono" onClick={() => onCite(t)}>tx:{t}</button></span>
                  )) : <span className="muted">–</span>}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}

function SourceRow({ n, id, t, chk, selected, onCite }: {
  n: number; id: number; t: Tx | undefined; chk: CitationCheck | undefined; selected: boolean;
  onCite: (id: number) => void;
}) {
  const status = chk?.status ?? "unchecked";
  return (
    <tr className={status === "fail" ? "row-bad" : selected ? "row-sel" : ""}>
      <td className="src-n">[{n}]</td>
      <td><button className="linkish mono" onClick={() => onCite(id)}>{id}</button></td>
      <td className="faint nowrap">{t?.timestamp?.slice(0, 16) ?? ""}</td>
      <td className="mono nowrap" title={`${t?.from ?? "?"} → ${t?.to ?? "?"}`}>{shortAcct(t?.from)} → {shortAcct(t?.to)}</td>
      <td className="num strong">{t ? money(t.amount_paid, t.payment_currency) : ""}</td>
      <td className="faint">{t?.payment_format ?? ""}</td>
      <td>
        {status === "pass" ? "Correct"
          : status === "fail" ? (
            <span className="bad" title={chk?.mismatches.map((m) => `${m.field}: cited ${m.cited}, record ${m.record}`).join("\n")}>
              Wrong {chk?.mismatches.map((m) => (m.field ?? "field").replaceAll("_", " ")).join(", ") || "field"}
            </span>
          ) : <span className="muted">Not checked</span>}
      </td>
    </tr>
  );
}

export function ReportView({ bundle, onCite, onAccount, selectedTx }: Props) {
  const checks = new Map(bundle.report.checks.map((c) => [c.tx_id, c]));
  const md = bundle.report.narrative_md ?? "";
  const refNo = numberCitations(md);
  // checks the narrative does not cite (older bundles) go after the numbered ones
  for (const c of bundle.report.checks) if (!refNo.has(c.tx_id)) refNo.set(c.tx_id, refNo.size + 1);
  const txById = new Map(bundle.graph.transactions.map((t) => [t.tx_id, t]));
  const v = bundle.report.verifier;
  const ctx: Ctx = { checks, refNo, onCite, onAccount, selectedTx };
  return (
    <section className="section">
      <div className="section-h">
        <h2>Agents' draft report</h2>
        {v.n_fail ? <span className="bad">{v.n_fail} citation{v.n_fail === 1 ? "" : "s"} wrong</span> : null}
      </div>
      <div>
        {md ? <Narrative md={md} ctx={ctx} /> : <p className="muted">No narrative in this case file.</p>}
        {bundle.report.claims?.length ? <Claims claims={bundle.report.claims} onCite={onCite} /> : null}
        {refNo.size ? (
          <details>
            <summary className="sources-h" style={{ cursor: "pointer" }}>Sources ({refNo.size})</summary>
            <div className="table-wrap">
              <table className="table compact">
                <tbody>
                  {[...refNo].map(([id, n]) => (
                    <SourceRow key={id} n={n} id={id} t={txById.get(id)} chk={checks.get(id)}
                      selected={selectedTx === id} onCite={onCite} />
                  ))}
                </tbody>
              </table>
            </div>
          </details>
        ) : null}
      </div>
    </section>
  );
}
