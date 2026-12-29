import { type ReactNode, useState } from "react";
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

const FORM: Record<string, { title: string; noteLabel: string; needNote: boolean; submit: string; done: string }> = {
  escalate: { title: "Escalate this case", noteLabel: "Reason (optional)", needNote: false, submit: "Escalate case", done: "You escalated this case" },
  no_further_action: { title: "Record no further action", noteLabel: "Reason", needNote: true, submit: "Record no further action", done: "You recorded no further action" },
  note: { title: "Add a note", noteLabel: "Note", needNote: true, submit: "Add note", done: "Your note was added" },
  assign: { title: "Assign this case to you", noteLabel: "", needNote: false, submit: "Assign to me", done: "The case is assigned to you" },
};

type FieldError = { field: "analyst" | "note" | null; msg: string } | null;

/** The analyst's actions on a case: the buttons go in the page header, the form and the
 *  confirmation go under it. */
export function useDecisionControls(d: Decisions | undefined): { buttons: ReactNode; panel: ReactNode } {
  const [open, setOpen] = useState<DecisionKind | null>(null);
  const [analyst, setAnalyst] = useState(readAnalyst);
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<FieldError>(null);
  const [done, setDone] = useState<string | null>(null);
  if (!d) return { buttons: null, panel: null };
  const st = d.state;
  const off = d.disabled != null || busy;

  const begin = (kind: DecisionKind) => { setOpen(kind); setError(null); setDone(null); };

  const send = async (kind: DecisionKind) => {
    const who = analyst.trim();
    if (!ANALYST_RE.test(who)) {
      setError({ field: "analyst", msg: "Enter your analyst ID, using letters, numbers or _ . : @ -" });
      return;
    }
    if (FORM[kind]?.needNote && !note.trim()) {
      setError({ field: "note", msg: kind === "note" ? "Enter a note" : "Enter a reason" });
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await d.record(kind, who, kind === "assign" ? "" : note.trim());
      try { localStorage.setItem(ANALYST_KEY, who); } catch { /* storage blocked */ }
      setOpen(null);
      setNote("");
      setDone(FORM[kind]?.done ?? "Saved");
    } catch (e) {
      setError({ field: null, msg: e instanceof Error ? e.message : String(e) });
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

  const buttons = (
    <>
      <div className="moj-button-group moj-button-group--inline">
        {st?.decision ? (
          <>
            <button type="button" className="govuk-button" onClick={() => void next()}>Next case</button>
            <button type="button" className="govuk-button govuk-button--secondary" disabled={off}
              onClick={() => begin(st.decision?.decision === "escalate" ? "no_further_action" : "escalate")}>
              Change decision
            </button>
          </>
        ) : (
          <>
            <button type="button" className="govuk-button" disabled={off} onClick={() => begin("escalate")}>Escalate</button>
            <button type="button" className="govuk-button govuk-button--secondary" disabled={off} onClick={() => begin("no_further_action")}>
              No further action
            </button>
          </>
        )}
      </div>
      <p className="govuk-body-s govuk-!-margin-bottom-0" style={{ textAlign: "right" }}>
        {!st?.assignee && !st?.decision ? (
          <><button type="button" className="app-link-button" disabled={off} onClick={() => begin("assign")}>Assign to me</button>{" "}<span className="app-secondary">or</span>{" "}</>
        ) : null}
        <button type="button" className="app-link-button" disabled={off} onClick={() => begin("note")}>add a note</button>
      </p>
      {d.disabled ? <p className="govuk-body-s app-secondary" style={{ textAlign: "right" }}>{d.disabled}</p> : null}
    </>
  );

  const f = open ? FORM[open] : undefined;
  const panel = (
    <>
      {done && !open ? (
        <div className="govuk-notification-banner govuk-notification-banner--success" role="alert">
          <div className="govuk-notification-banner__header">
            <h2 className="govuk-notification-banner__title">Success</h2>
          </div>
          <div className="govuk-notification-banner__content">
            <h3 className="govuk-notification-banner__heading">{done}</h3>
            <p className="govuk-body">It is recorded in the decision log.</p>
          </div>
        </div>
      ) : null}
      {open && f ? (
        <div className="moj-ticket-panel app-decision-form">
          <section className="moj-ticket-panel__content">
            <form noValidate onSubmit={(e) => { e.preventDefault(); void send(open); }}>
              <h2 className="govuk-heading-m">{f.title}</h2>
              {error ? (
                <div className="govuk-error-summary" role="alert" tabIndex={-1}>
                  <h2 className="govuk-error-summary__title">There is a problem</h2>
                  <div className="govuk-error-summary__body">
                    <ul className="govuk-list govuk-error-summary__list">
                      <li>{error.field ? <a href={`#decision-${error.field}`} onClick={(e) => { e.preventDefault(); document.getElementById(`decision-${error.field}`)?.focus(); }}>{error.msg}</a> : error.msg}</li>
                    </ul>
                  </div>
                </div>
              ) : null}
              <div className={`govuk-form-group${error?.field === "analyst" ? " govuk-form-group--error" : ""}`}>
                <label className="govuk-label govuk-label--s" htmlFor="decision-analyst">Your analyst ID</label>
                <div className="govuk-hint">For example, jlee</div>
                {error?.field === "analyst" ? <p className="govuk-error-message"><span className="govuk-visually-hidden">Error:</span> {error.msg}</p> : null}
                <input id="decision-analyst" className={`govuk-input govuk-input--width-10${error?.field === "analyst" ? " govuk-input--error" : ""}`}
                  value={analyst} onChange={(e) => setAnalyst(e.target.value)} maxLength={64} spellCheck={false} autoComplete="username" autoFocus={!analyst} />
              </div>
              {open !== "assign" ? (
                <div className={`govuk-form-group${error?.field === "note" ? " govuk-form-group--error" : ""}`}>
                  <label className="govuk-label govuk-label--s" htmlFor="decision-note">{f.noteLabel}</label>
                  {error?.field === "note" ? <p className="govuk-error-message"><span className="govuk-visually-hidden">Error:</span> {error.msg}</p> : null}
                  <textarea id="decision-note" className={`govuk-textarea${error?.field === "note" ? " govuk-textarea--error" : ""}`}
                    rows={3} value={note} onChange={(e) => setNote(e.target.value)} maxLength={2000} autoFocus={!!analyst} />
                </div>
              ) : null}
              <div className="govuk-button-group">
                <button type="submit" className="govuk-button" disabled={busy}>{f.submit}</button>
                <button type="button" className="app-link-button" onClick={() => { setOpen(null); setError(null); }}>Cancel</button>
              </div>
            </form>
          </section>
        </div>
      ) : null}
    </>
  );
  return { buttons, panel };
}

const KIND_TEXT: Record<string, string> = {
  escalate: "Escalated",
  no_further_action: "No further action",
  assign: "Assigned",
  note: "Note added",
};

/** The case's decision history, newest first, as an MOJ timeline. */
export function DecisionHistory({ d }: { d: Decisions }) {
  const recs = [...(d.state?.records ?? [])].reverse();
  if (!recs.length) return <p className="govuk-body app-secondary">No decision yet.</p>;
  return (
    <>
      {d.state && !d.state.log_verified ? <p className="govuk-body app-error govuk-!-font-weight-bold">The decision log fails its hash check.</p> : null}
      <div className="moj-timeline">
        {recs.map((r) => (
          <div key={r.seq} className="moj-timeline__item">
            <div className="moj-timeline__header">
              <h3 className="moj-timeline__title">{KIND_TEXT[r.decision] ?? r.decision}</h3>{" "}
              <p className="moj-timeline__byline">by {r.analyst}</p>
            </div>
            <p className="moj-timeline__date"><time dateTime={r.ts}>{longDate(r.ts.slice(0, 16).replace("T", " "))} UTC</time></p>
            {r.note ? <div className="moj-timeline__description" style={{ whiteSpace: "pre-wrap" }}>{r.note}</div> : null}
          </div>
        ))}
      </div>
    </>
  );
}
