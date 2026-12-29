import { useState } from "react";
import { getCases, type DecisionKind, type DecisionState } from "../api";
import { go } from "../nav";
import { longDate } from "../format";

const ANALYST_KEY = "mailo-analyst";
const ANALYST_RE = /^[A-Za-z0-9_.:@-]{1,64}$/;

function readAnalyst(): string {
  try {
    return localStorage.getItem(ANALYST_KEY) ?? "";
  } catch {
    return "";
  }
}

export interface Decisions {
  caseId: string;
  state: DecisionState | null;
  /** why the buttons are off (no backend, run still going); null when they work */
  disabled: string | null;
  record: (decision: DecisionKind, analyst: string, note: string) => Promise<void>;
}

const PROMPT: Record<string, { title: string; noteLabel: string; needNote: boolean }> = {
  escalate: { title: "Escalate for a filing decision", noteLabel: "Reason (optional)", needNote: false },
  no_further_action: { title: "No further action", noteLabel: "Reason", needNote: true },
  note: { title: "Add a note", noteLabel: "Note", needNote: true },
};

/** The analyst's actions on a case, top right of the case page. */
export function DecisionBar({ d }: { d: Decisions }) {
  const [open, setOpen] = useState<DecisionKind | null>(null);
  const [analyst, setAnalyst] = useState(readAnalyst);
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const st = d.state;
  const off = d.disabled != null || busy;

  const send = async (kind: DecisionKind) => {
    const who = analyst.trim();
    if (!ANALYST_RE.test(who)) {
      setError("Enter your analyst ID (letters, digits, _ . : @ -).");
      return;
    }
    if (PROMPT[kind]?.needNote && !note.trim()) {
      setError("Give a reason.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await d.record(kind, who, note.trim());
      try { localStorage.setItem(ANALYST_KEY, who); } catch { /* storage blocked */ }
      setOpen(null);
      setNote("");
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const next = async () => {
    try {
      const { cases } = await getCases();
      const i = cases.findIndex((c) => c.case_id === d.caseId);
      const after = [...cases.slice(i + 1), ...cases.slice(0, Math.max(0, i))];
      const n = after.find((c) => !c.decision);
      go(n ? `#/case/${n.case_id}` : "#/cases");
    } catch {
      go("#/cases");
    }
  };

  const assign = async () => {
    const who = analyst.trim();
    if (!ANALYST_RE.test(who)) {
      setOpen("assign");
      return;
    }
    setBusy(true);
    try { await d.record("assign", who, ""); } catch (e) { setError(String(e)); } finally { setBusy(false); }
  };

  const p = open ? PROMPT[open] : undefined;
  return (
    <div className="actions-bar">
      {st?.assignee && !st.decision ? <span className="muted">Assigned to {st.assignee}</span> : null}
      {!st?.assignee && !st?.decision ? (
        <button className="btn" disabled={off} onClick={() => void assign()} title={d.disabled ?? undefined}>Assign to me</button>
      ) : null}
      <button className="btn" disabled={off} onClick={() => { setOpen("note"); setError(null); }} title={d.disabled ?? undefined}>Add note</button>
      {st?.decision ? (
        <>
          <button className="btn" disabled={off} onClick={() => { setOpen(st.decision?.decision === "escalate" ? "no_further_action" : "escalate"); setError(null); }}>
            Change decision
          </button>
          <button className="btn primary" onClick={() => void next()}>Next case</button>
        </>
      ) : (
        <>
          <button className="btn" disabled={off} onClick={() => { setOpen("no_further_action"); setError(null); }} title={d.disabled ?? undefined}>
            No further action
          </button>
          <button className="btn primary" disabled={off} onClick={() => { setOpen("escalate"); setError(null); }} title={d.disabled ?? undefined}>
            Escalate
          </button>
        </>
      )}
      {d.disabled ? <span className="faint small">{d.disabled}</span> : null}

      {open ? (
        <div className="popover" role="dialog" aria-label={p?.title ?? "Analyst ID"}>
          <h3>{p?.title ?? "Who are you?"}</h3>
          <label>Analyst ID
            <input className="input" value={analyst} onChange={(e) => setAnalyst(e.target.value)} placeholder="e.g. jlee" maxLength={64} autoFocus={!analyst} />
          </label>
          {p ? (
            <label>{p.noteLabel}
              <textarea className="input" rows={3} value={note} onChange={(e) => setNote(e.target.value)} maxLength={2000} autoFocus={!!analyst} />
            </label>
          ) : null}
          {error ? <div className="bad small">{error}</div> : null}
          <div className="popover-actions">
            <button className="btn" onClick={() => { setOpen(null); setError(null); }}>Cancel</button>
            <button className="btn primary" disabled={busy} onClick={() => void (open === "assign" ? assign().then(() => setOpen(null)) : send(open))}>
              {open === "escalate" ? "Escalate" : open === "no_further_action" ? "Record decision" : open === "note" ? "Add note" : "Assign to me"}
            </button>
          </div>
        </div>
      ) : null}
    </div>
  );
}

const KIND_TEXT: Record<string, string> = {
  escalate: "escalated the case",
  no_further_action: "recorded no further action",
  assign: "took the case",
  note: "added a note",
};

/** The case's decision history, newest first. */
export function DecisionHistory({ d }: { d: Decisions }) {
  const recs = [...(d.state?.records ?? [])].reverse();
  if (!recs.length) return <p className="muted" style={{ margin: 0 }}>No decision yet.</p>;
  return (
    <ul className="history">
      {recs.map((r) => (
        <li key={r.seq}>
          <div><span className="strong">{r.analyst}</span> {KIND_TEXT[r.decision] ?? r.decision}</div>
          {r.note ? <div className="note">{r.note}</div> : null}
          <div className="faint small">{longDate(r.ts.slice(0, 16).replace("T", " "))} UTC</div>
        </li>
      ))}
      {d.state && !d.state.log_verified ? <li className="bad small">The decision log fails its hash check.</li> : null}
    </ul>
  );
}
