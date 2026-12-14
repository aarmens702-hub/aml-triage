import { Fragment, type ReactNode } from "react";
import type { Bundle, CitationCheck } from "../bundle";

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
