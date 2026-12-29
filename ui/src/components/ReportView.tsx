import { Fragment, type ReactNode } from "react";
import type { Bundle, CitationCheck, Claim } from "../bundle";
import { pretty } from "../format";

interface Props {
  bundle: Bundle;
  onCite: (txId: number) => void;
  selectedTx: number | null;
}

const INLINE = /(\[tx:\d+\]|\*\*[^*]+\*\*|`[^`]+`|\*[^*\s][^*]*\*)/g;

function Inline({ text, checks, onCite, selectedTx }: {
  text: string; checks: Map<number, CitationCheck>; onCite: (id: number) => void; selectedTx: number | null;
}) {
  const parts = text.split(INLINE);
  return (
    <>
      {parts.map((p, i) => {
        const cite = /^\[tx:(\d+)\]$/.exec(p);
        if (cite) {
          const id = Number(cite[1]);
          const chk = checks.get(id);
          const status = chk?.status ?? "unchecked";
          const mark = status === "pass" ? "✓" : status === "fail" ? "✗" : "?";
          const why = chk?.mismatches.map((m) => `${m.field}: cited ${m.cited}, record ${m.record}`).join("; ");
          return (
            <button key={i} className={`cite cite-${status}${selectedTx === id ? " cite-sel" : ""}`}
              onClick={() => onCite(id)}
              title={`tx ${id}: verifier ${status}${why ? ` (${why})` : ""}. Click to show in the graph.`}>
              tx:{id}<span aria-hidden> {mark}</span>
            </button>
          );
        }
        if (p.startsWith("**") && p.endsWith("**")) return <strong key={i}>{p.slice(2, -2)}</strong>;
        if (p.startsWith("`") && p.endsWith("`")) return <code key={i}>{p.slice(1, -1)}</code>;
        if (p.length > 2 && p.startsWith("*") && p.endsWith("*")) return <em key={i}>{p.slice(1, -1)}</em>;
        return <Fragment key={i}>{p}</Fragment>;
      })}
    </>
  );
}

/** A small Markdown subset (headings, paragraphs, lists, bold/italic/code, [tx:ID] cites). */
function Narrative({ md, ...rest }: {
  md: string; checks: Map<number, CitationCheck>; onCite: (id: number) => void; selectedTx: number | null;
}) {
  const blocks: ReactNode[] = [];
  let para: string[] = [];
  let list: string[] = [];
  const flush = () => {
    if (para.length) {
      blocks.push(<p key={blocks.length}><Inline text={para.join(" ")} {...rest} /></p>);
      para = [];
    }
    if (list.length) {
      blocks.push(
        <ul key={blocks.length}>
          {list.map((li, i) => <li key={i}><Inline text={li} {...rest} /></li>)}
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
      blocks.push(<Tag key={blocks.length}><Inline text={h[2] ?? ""} {...rest} /></Tag>);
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
  return <div className="narrative">{blocks}</div>;
}

function checkedBy(v: string | string[] | null): string {
  const names = (Array.isArray(v) ? v : v ? [v] : []).map((x) => String(x).replaceAll("_", " "));
  return names.length ? `${names.join(" + ")} · ` : "";
}

function ClaimNotes({ c }: { c: Claim }) {
  const notes = [];
  if (c.taint.includes("memo_text")) {
    notes.push(<span key="memo" className="chip chip-warn" title="at least one record this claim rests on carries memo text">rests on memo-derived evidence</span>);
  }
  if (c.kind === "judgement" || c.flag === "analyst_opinion" || c.taint.includes("writer_judgement")) {
    notes.push(<span key="op" className="chip" title="the writer's judgement, not a checked fact">opinion</span>);
  }
  if (c.flag === "model_output" || c.taint.includes("model_output")) {
    notes.push(<span key="mo" className="chip" title="a model's score, not evidence">model output</span>);
  }
  return notes.length ? <span className="chips">{notes}</span> : <span className="muted">–</span>;
}

/** Claims-first drafts (docs/claims.md): each typed claim's code check and the verifier's
 *  verdict, with code-computed taint. The claim text itself is in the narrative. */
function Claims({ claims, onCite }: { claims: Claim[]; onCite: (id: number) => void }) {
  const nPass = claims.filter((c) => c.status === "pass").length;
  return (
    <>
      <div className="subhead">
        <h3>Claims</h3>
        <span className="muted small">{nPass} of {claims.length} pass the code check</span>
      </div>
      <div className="table-wrap">
        <table className="checks claims">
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
                  {c.verdict_reason ? <span className="muted"> · {pretty(c.verdict_reason)}</span> : null}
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

export function ReportView({ bundle, onCite, selectedTx }: Props) {
  const checks = new Map(bundle.report.checks.map((c) => [c.tx_id, c]));
  const v = bundle.report.verifier;
  return (
    <section className="panel report" aria-labelledby="report-h">
      <div className="panel-head">
        <h2 id="report-h">Draft report</h2>
        <span className="muted small">click a citation to find it in the graph</span>
      </div>
      {bundle.report.narrative_md ? (
        <Narrative md={bundle.report.narrative_md} checks={checks} onCite={onCite} selectedTx={selectedTx} />
      ) : (
        <p className="muted">No narrative in this bundle.</p>
      )}

      {bundle.report.claims?.length ? <Claims claims={bundle.report.claims} onCite={onCite} /> : null}

      <div className="subhead">
        <h3>Verifier</h3>
        <span className="muted small">
          {checkedBy(v.checked_by)}field-by-field against the ledger
        </span>
      </div>
      <div className="table-wrap">
        <table className="checks">
          <thead>
            <tr><th>Citation</th><th>Result</th><th>Fields</th><th>Mismatch</th></tr>
          </thead>
          <tbody>
            {bundle.report.checks.map((c) => (
              <tr key={c.tx_id} className={c.status === "fail" ? "row-bad" : ""}>
                <td>
                  <button className="linkish mono" onClick={() => onCite(c.tx_id)}>tx:{c.tx_id}</button>
                </td>
                <td>
                  <span className={c.status === "pass" ? "ok" : c.status === "fail" ? "bad" : "muted"}>
                    {c.status === "pass" ? "✓ pass" : c.status === "fail" ? "✗ fail" : "unchecked"}
                  </span>
                </td>
                <td className="muted small">{c.fields_checked.join(", ") || "–"}</td>
                <td className="small">
                  {c.mismatches.length
                    ? c.mismatches.map((m, i) => (
                      <div key={i}>{m.field}: <span className="bad">{m.cited}</span> vs {m.record}</div>
                    ))
                    : "–"}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
