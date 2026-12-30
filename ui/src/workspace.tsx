// Analyst workspace screens: queue, live investigation, case files, optional review.
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  eventsUrl, getCase, getCases, getQueue, getRun, getRuns, startInvestigation, submitReview,
  type CaseEntry, type Health, type QueuePage, type RunInfo,
} from "./api";
import { parseBundle, safeRecommendation, type Bundle } from "./bundle";
import { CaseView } from "./CaseView";
import { go } from "./nav";
import { useDecisions } from "./useDecisions";
import { DECISION_LABEL as ANALYST_DECISION, REC_LABEL, amountText, score, shortAcct, shortDate, topShare } from "./format";
import { Inset, Problem, Tag, type TagColour } from "./components/gov";
import { STEP_ORDER, TERMINAL, foldEvents, type LiveEvent, type RunMeta } from "./live";

export const STATUS_LABEL: Record<string, string> = {
  new: "Not investigated",
  queued: "Queued",
  running: "Investigating",
  awaiting_review: "Awaiting review",
  case_file_ready: "Awaiting decision",
  error: "Run failed",
};

const DECISION_LABEL: Record<string, string> = {
  accept: "Accept the draft recommendation",
  escalate: "Escalate for review",
  low_priority: "Low priority for review",
  skip: "Skip review",
};


const recLabel = (r: string | null | undefined) =>
  r ? REC_LABEL[safeRecommendation(r).rec] : "–";

// ---- queue ------------------------------------------------------------------------------------

const PAGE = 50;

const STATUS_TAG: Record<string, TagColour> = {
  queued: "grey", running: "turquoise", awaiting_review: "purple", case_file_ready: "blue", error: "red",
};

/** The status cell: the analyst's decision if there is one, else the run's state. */
function StatusTag({ decision, status }: { decision?: string | null; status: string }) {
  if (decision) return <Tag colour={decision === "escalate" ? "orange" : "grey"}>{ANALYST_DECISION[decision]}</Tag>;
  if (status === "new") return <>New</>;
  return <Tag colour={STATUS_TAG[status]}>{STATUS_LABEL[status] ?? status}</Tag>;
}

export function QueueView({ health }: { health: Health }) {
  const [page, setPage] = useState<QueuePage | null>(null);
  const [offset, setOffset] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const [starting, setStarting] = useState<number | null>(null);

  const load = useCallback(async () => {
    try {
      setPage(await getQueue(offset, PAGE));
      setError(null);
    } catch (e) {
      setError(`Could not load the alerts: ${e instanceof Error ? e.message : String(e)}`);
    }
  }, [offset]);

  useEffect(() => { void load(); }, [load]);
  const active = page?.items.some((i) => ["queued", "running", "awaiting_review"].includes(i.status));
  useEffect(() => {
    if (!active) return;
    const id = window.setInterval(() => void load(), 3000);
    return () => window.clearInterval(id);
  }, [active, load]);

  const start = async (tx: number) => {
    setStarting(tx);
    try {
      const run = await startInvestigation(tx);
      go(`#/runs/${run.run_id}`);
    } catch (e) {
      setError(`Could not start the investigation: ${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setStarting(null);
    }
  };

  const cols = page?.columns ?? { calibrated_probability: false, reasons: false };
  const owners = !!page?.items.some((i) => i.assignee);
  const cell = "govuk-table__cell";
  const th = (label: string, extra = "") => <th key={label} scope="col" className={`govuk-table__header ${extra}`.trim()}>{label}</th>;
  return (
    <>
      {error ? <Problem>{error}</Problem> : null}
      <h1 className="govuk-heading-xl govuk-!-margin-bottom-4">Alerts</h1>
      <p className="govuk-body-l">
        {page ? `${page.total.toLocaleString()} alerts, highest model risk first.` : "Loading alerts."}
        {health.busy ? " One investigation is running." : ""}
        {health.queued ? ` ${health.queued} queued.` : ""}
      </p>
      {!page ? <p className="app-loading">Loading…</p> : (
        <div className="app-table-wrap">
          <table className="govuk-table govuk-!-font-size-16 app-queue">
            <thead className="govuk-table__head">
              <tr className="govuk-table__row">
                {th("Alert")}
                {th("Amount", "app-num")}
                {th("From")}
                {th("To")}
                {th("Date")}
                {cols.reasons ? th("Main signal") : null}
                {th("Status")}
                {owners ? th("Owner") : null}
                <th scope="col" className="govuk-table__header"><span className="govuk-visually-hidden">Action</span></th>
              </tr>
            </thead>
            <tbody className="govuk-table__body">
              {page.items.map((i) => {
                const busy = ["queued", "running", "awaiting_review"].includes(i.status);
                return (
                  <tr key={i.alert_tx} className="govuk-table__row">
                    <td className={cell}>
                      <strong>{i.alert_tx}</strong>
                      <div className="app-secondary">{i.payment_format ?? ""}</div>
                    </td>
                    <td className={`${cell} app-num`} title={`detector ${score(i.detector_score)}, re-ranker ${score(i.reranker_score)}, ${topShare(i.percentile).toLowerCase()} of alerts${i.calibrated_probability != null ? `, calibrated p ${(i.calibrated_probability * 100).toFixed(1)}%` : ""}`}>
                      {amountText(i.amount, i.currency)}
                    </td>
                    <td className={`${cell} app-nowrap`} title={i.from_account ?? ""}>{shortAcct(i.from_account)}</td>
                    <td className={`${cell} app-nowrap`} title={i.to_account ?? ""}>{shortAcct(i.to_account)}</td>
                    <td className={`${cell} app-nowrap`}>{shortDate(i.timestamp)}</td>
                    {cols.reasons ? (
                      <td className={cell} title={i.reasons.map((r) => r.text).join("\n")}>
                        {i.reasons.length ? shortReason(topReason(i.reasons).text) : "–"}
                      </td>
                    ) : null}
                    <td className={cell}><StatusTag decision={i.decision} status={i.status} /></td>
                    {owners ? <td className={cell}>{i.assignee ?? ""}</td> : null}
                    <td className={`${cell} app-nowrap`} style={{ textAlign: "right" }}>
                      {i.status === "case_file_ready" && i.case_id ? (
                        <a className="govuk-link" href={`#/case/${i.case_id}`}>View case<span className="govuk-visually-hidden"> for alert {i.alert_tx}</span></a>
                      ) : busy && i.run_id ? (
                        <a className="govuk-link" href={`#/runs/${i.run_id}`}>Watch<span className="govuk-visually-hidden"> alert {i.alert_tx}</span></a>
                      ) : (
                        <button type="button" className="app-link-button" disabled={starting != null} onClick={() => void start(i.alert_tx)}>
                          {starting === i.alert_tx ? "Starting…" : "Investigate"}<span className="govuk-visually-hidden"> alert {i.alert_tx}</span>
                        </button>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      {page && page.total > PAGE ? (
        <nav className="govuk-pagination govuk-pagination--block" aria-label="Pagination">
          {offset > 0 ? (
            <div className="govuk-pagination__prev">
              <a className="govuk-link govuk-pagination__link" href={window.location.hash} rel="prev"
                onClick={(e) => { e.preventDefault(); setOffset(Math.max(0, offset - PAGE)); window.scrollTo(0, 0); }}>
                <svg className="govuk-pagination__icon govuk-pagination__icon--prev" xmlns="http://www.w3.org/2000/svg" height="13" width="15" aria-hidden="true" focusable="false" viewBox="0 0 15 13"><path d="m6.5938-0.0078125-6.7266 6.7266 6.7441 6.4062 1.377-1.449-4.1856-3.9768h12.896v-2h-12.984l4.2931-4.293-1.414-1.414z"></path></svg>
                <span className="govuk-pagination__link-title">Previous<span className="govuk-visually-hidden"> page</span></span>
                <span className="govuk-visually-hidden">:</span>
                <span className="govuk-pagination__link-label">{(offset - PAGE + 1).toLocaleString()} to {offset.toLocaleString()}</span>
              </a>
            </div>
          ) : null}
          {offset + PAGE < page.total ? (
            <div className="govuk-pagination__next">
              <a className="govuk-link govuk-pagination__link" href={window.location.hash} rel="next"
                onClick={(e) => { e.preventDefault(); setOffset(offset + PAGE); window.scrollTo(0, 0); }}>
                <svg className="govuk-pagination__icon govuk-pagination__icon--next" xmlns="http://www.w3.org/2000/svg" height="13" width="15" aria-hidden="true" focusable="false" viewBox="0 0 15 13"><path d="m8.107-0.0078125-1.4136 1.414 4.2926 4.293h-12.986v2h12.896l-4.1855 3.9766 1.377 1.4492 6.7441-6.4062-6.7246-6.7266z"></path></svg>
                <span className="govuk-pagination__link-title">Next<span className="govuk-visually-hidden"> page</span></span>
                <span className="govuk-visually-hidden">:</span>
                <span className="govuk-pagination__link-label">{(offset + PAGE + 1).toLocaleString()} to {Math.min(page.total, offset + 2 * PAGE).toLocaleString()}</span>
              </a>
            </div>
          ) : null}
        </nav>
      ) : null}
    </>
  );
}

/** The driver that is not the detector score itself (already behind the ranking). */
function topReason<T extends { text: string; feature: string | null }>(rs: T[]): T {
  return rs.find((r) => !/detector score/i.test(r.text)) ?? (rs[0] as T);
}

/** "sender money received in last 3 d: $66,610 (high); raises the score" ->
 *  "Sender money received in last 3 d: $66,610". */
function shortReason(text: string): string {
  const t = text.replace(/;\s*(raises|lowers) the score\.?$/i, "").replace(/\s*\((high|low)\)/gi, "");
  return t.charAt(0).toUpperCase() + t.slice(1);
}

// ---- case list --------------------------------------------------------------------------------

const SOURCE_LABEL: Record<string, string> = {
  workspace: "Workspace run", recorded: "Recorded run", fixture: "Synthetic fixture",
};

export function CasesView() {
  const [cases, setCases] = useState<CaseEntry[] | null>(null);
  const [runs, setRuns] = useState<RunInfo[]>([]);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    (async () => {
      try {
        const [c, r] = await Promise.all([getCases(), getRuns()]);
        setCases(c.cases);
        setRuns(r.runs);
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      }
    })();
  }, []);
  const activeRuns = runs.filter((r) => ["queued", "running", "awaiting_review"].includes(r.status));
  const failed = runs.filter((r) => r.status === "error");
  const cell = "govuk-table__cell";
  const waiting = cases?.filter((c) => !c.decision).length ?? 0;
  const owners = !!cases?.some((c) => c.assignee);
  return (
    <>
      {error ? <Problem>{error}</Problem> : null}
      <h1 className="govuk-heading-xl govuk-!-margin-bottom-4">Case files</h1>
      {cases ? <p className="govuk-body-l">{cases.length} case file{cases.length === 1 ? "" : "s"}, {waiting} awaiting a decision.</p> : null}
      {activeRuns.length ? (
        <>
          <h2 className="govuk-heading-m">In progress</h2>
          <ul className="govuk-list">
            {activeRuns.map((r) => (
              <li key={r.run_id}>
                <a className="govuk-link" href={`#/runs/${r.run_id}`}>Alert {r.alert_tx}</a>
                <span className="app-secondary"> {(STATUS_LABEL[r.status] ?? r.status).toLowerCase()}</span>
              </li>
            ))}
          </ul>
        </>
      ) : null}
      {!cases ? <p className="app-loading">Loading…</p> : cases.length === 0 ? <p className="govuk-body">No case files yet.</p> : (
        <div className="app-table-wrap">
          <table className="govuk-table govuk-!-font-size-16">
            <thead className="govuk-table__head">
              <tr className="govuk-table__row">
                {["Alert", "Status", "Agents recommend", ...(owners ? ["Owner"] : []), "Source", "Finished"].map((h) => <th key={h} scope="col" className="govuk-table__header">{h}</th>)}
              </tr>
            </thead>
            <tbody className="govuk-table__body">
              {cases.map((c) => (
                <tr key={c.case_id} className="govuk-table__row">
                  <td className={cell}><a className="govuk-link" href={`#/case/${c.case_id}`}>{c.alert_tx != null ? `Alert ${c.alert_tx}` : c.case_id}</a></td>
                  <td className={cell}>{c.decision ? <StatusTag decision={c.decision} status="case_file_ready" /> : <Tag colour="blue">Awaiting decision</Tag>}</td>
                  <td className={cell}>{recLabel(c.recommendation)}</td>
                  {owners ? <td className={cell}>{c.assignee ?? ""}</td> : null}
                  <td className={cell} title={c.replay_of ? `replay of ${c.replay_of}` : ""}>{SOURCE_LABEL[c.source] ?? c.source}{c.replay_of ? " (replay)" : ""}</td>
                  <td className={`${cell} app-nowrap`}>{c.finished_at ? shortDate(c.finished_at.slice(0, 16).replace("T", " ")) : "–"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {failed.length ? (
        <>
          <h2 className="govuk-heading-m">Runs that failed</h2>
          <ul className="govuk-list">
            {failed.map((r) => (
              <li key={r.run_id}>
                <a className="govuk-link" href={`#/runs/${r.run_id}`}>Alert {r.alert_tx}</a>
                <span className="app-secondary">: {r.error ?? "error"}</span>
              </li>
            ))}
          </ul>
        </>
      ) : null}
    </>
  );
}

// ---- live run ---------------------------------------------------------------------------------

const OPTIONAL_STEPS = new Set<string>(["revise", "obligations", "vendor_screen"]);

function stepText(meta: RunMeta): string | null {
  const steps = STEP_ORDER.filter((s) => (s === "human_review" ? meta.review !== "none" : true))
    // revise, obligations and vendor_screen show once they ran (older recordings lack the last two)
    .filter((s) => !OPTIONAL_STEPS.has(s) || meta.steps[s]);
  const active = steps.find((s) => meta.steps[s] === "active");
  const done = steps.filter((s) => meta.steps[s] === "done").length;
  if (meta.status === "case_file_ready") return null;
  return `Step ${Math.min(steps.length, done + (active ? 1 : 0))} of ${steps.length}${active ? `: ${active.replaceAll("_", " ")}` : ""}`;
}

function ReviewPanel({ meta, onDone }: { meta: RunMeta; onDone: () => void }) {
  const req = meta.reviewRequest;
  const [approver, setApprover] = useState("");
  const [note, setNote] = useState("");
  const [choice, setChoice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  if (!req || meta.review === "none") return null;
  const send = async () => {
    if (!/^[A-Za-z0-9_.:@-]{1,64}$/.test(approver.trim())) { setError("Enter your analyst ID"); return; }
    if (!choice) { setError("Select a review decision"); return; }
    setBusy(true);
    setError(null);
    try {
      await submitReview(meta.runId, choice, approver.trim(), note);
      onDone();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="moj-ticket-panel app-decision-form">
      <section className="moj-ticket-panel__content">
        <form noValidate onSubmit={(e) => { e.preventDefault(); void send(); }}>
          <h2 className="govuk-heading-m">Review the draft</h2>
          <p className="govuk-body">
            The agents recommend <strong>{recLabel(req.recommendation).toLowerCase()}</strong>
            {req.n_open_issues != null ? <> with {req.n_open_issues} open issue{req.n_open_issues === 1 ? "" : "s"}</> : null}.
            Your review goes into the audit log.
          </p>
          {error ? <Problem>{error}</Problem> : null}
          <div className="govuk-form-group">
            <fieldset className="govuk-fieldset">
              <legend className="govuk-fieldset__legend govuk-fieldset__legend--s">Your review decision</legend>
              <div className="govuk-radios govuk-radios--small">
                {req.options.map((o) => (
                  <div key={o} className="govuk-radios__item">
                    <input className="govuk-radios__input" id={`review-${o}`} name="review" type="radio" value={o}
                      checked={choice === o} onChange={() => setChoice(o)} />
                    <label className="govuk-label govuk-radios__label" htmlFor={`review-${o}`}>{DECISION_LABEL[o] ?? o}</label>
                  </div>
                ))}
              </div>
            </fieldset>
          </div>
          <div className="govuk-form-group">
            <label className="govuk-label govuk-label--s" htmlFor="review-approver">Your analyst ID</label>
            <input id="review-approver" className="govuk-input govuk-input--width-10" value={approver}
              onChange={(e) => setApprover(e.target.value)} maxLength={64} spellCheck={false} />
          </div>
          <div className="govuk-form-group">
            <label className="govuk-label govuk-label--s" htmlFor="review-note">Note (optional)</label>
            <textarea id="review-note" className="govuk-textarea" rows={2} value={note} onChange={(e) => setNote(e.target.value)} maxLength={1000} />
          </div>
          <button type="submit" className="govuk-button" disabled={busy}>Send review</button>
        </form>
      </section>
    </div>
  );
}

export function LiveRunView({ runId, themeKey }: { runId: string; themeKey: string }) {
  const [events, setEvents] = useState<LiveEvent[]>([]);
  const [conn, setConn] = useState<"connecting" | "open" | "ended" | "lost">("connecting");
  const [notFound, setNotFound] = useState(false);
  const seen = useRef(-1);

  useEffect(() => {
    let es: EventSource | null = null;
    let cancelled = false;
    seen.current = -1;
    setEvents([]);
    (async () => {
      try {
        await getRun(runId);
      } catch {
        setNotFound(true);
        return;
      }
      if (cancelled) return;
      es = new EventSource(eventsUrl(runId));
      es.onopen = () => setConn("open");
      es.onmessage = (m) => {
        let e: LiveEvent;
        try { e = JSON.parse(m.data) as LiveEvent; } catch { return; }
        if (typeof e.seq !== "number" || e.seq <= seen.current) return;
        seen.current = e.seq;
        setEvents((prev) => [...prev, e]);
        if (TERMINAL.has(e.type)) {
          es?.close(); // the server ends the stream; stop EventSource from reconnecting
          setConn("ended");
        }
      };
      // readyState 2: the browser gave up reconnecting
      es.onerror = () => { if (es?.readyState === 2) setConn("lost"); };
    })();
    return () => { cancelled = true; es?.close(); };
  }, [runId]);

  const { meta, bundle } = useMemo(() => foldEvents(runId, events), [runId, events]);
  const ready = meta.status === "case_file_ready" && !!meta.caseId;
  const decisions = useDecisions(meta.caseId ?? runId, ready ? null : "Available when the investigation finishes.");

  if (notFound) return <Problem>There is no investigation {runId}. <a className="govuk-link" href="#/queue">Go back to the alerts</a></Problem>;

  const otherAlert = meta.replayOf && bundle.case.alert.tx_id != null && meta.alertTx != null && bundle.case.alert.tx_id !== meta.alertTx;
  const step = stepText(meta);
  const crumbs = [{ label: "Alerts", href: "#/queue" }, { label: `Alert ${meta.alertTx ?? bundle.case.alert.tx_id ?? ""}` }];
  return (
    <>
      {meta.error ? <Problem>The investigation failed: {meta.error}</Problem> : null}
      {otherAlert ? <Inset>No recording exists for alert {meta.alertTx}, so this replays alert {bundle.case.alert.tx_id}.</Inset> : null}
      {meta.status === "queued" ? (
        <p className="app-loading">Queued{meta.position ? `, ${meta.position} ahead` : ""}. One investigation runs at a time.</p>
      ) : (
        <CaseView key={runId} bundle={bundle} themeKey={themeKey} pending
          source={meta.runner === "replay" ? `Replay of ${meta.replayOf ?? "a recorded run"}` : "Live run"}
          crumbs={crumbs}
          status={<>
            <ReviewPanel meta={meta} onDone={() => undefined} />
            {ready ? (
              <div className="govuk-notification-banner" role="region" aria-labelledby="run-done-title">
                <div className="govuk-notification-banner__header">
                  <h2 className="govuk-notification-banner__title" id="run-done-title">Important</h2>
                </div>
                <div className="govuk-notification-banner__content">
                  <p className="govuk-notification-banner__heading">
                    The investigation has finished. <a className="govuk-notification-banner__link" href={`#/case/${meta.caseId}`}>Open the case file</a>
                  </p>
                </div>
              </div>
            ) : (
              <Inset>
                <Tag colour={STATUS_TAG[meta.status]}>{STATUS_LABEL[meta.status] ?? meta.status}</Tag>{" "}
                {step ?? ""}
                {conn === "lost" ? <strong className="app-error"> Connection lost, retrying.</strong> : null}
              </Inset>
            )}
          </>}
          decisions={decisions}
          live={!TERMINAL.has(events[events.length - 1]?.type ?? "")} />
      )}
    </>
  );
}

// ---- finished case file -----------------------------------------------------------------------

export function CaseFileView({ caseId, themeKey }: { caseId: string; themeKey: string }) {
  const [bundle, setBundle] = useState<Bundle | null>(null);
  const [warnings, setWarnings] = useState<string[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [entry, setEntry] = useState<CaseEntry | null>(null);
  useEffect(() => {
    setBundle(null);
    (async () => {
      try {
        const { bundle: b, warnings: w } = parseBundle(await getCase(caseId));
        setBundle(b);
        setWarnings(w);
        document.title = `Alert ${b.case.alert.tx_id ?? b.case.case_id} – Mailo`;
        const list = await getCases().catch(() => ({ cases: [] as CaseEntry[] }));
        setEntry(list.cases.find((c) => c.case_id === caseId) ?? null);
      } catch (e) {
        setError(`Could not load case ${caseId}: ${e instanceof Error ? e.message : String(e)}`);
      }
    })();
  }, [caseId]);
  const decisions = useDecisions(caseId, null);
  const source = bundle?.fixture ? "Synthetic fixture" : entry?.replay_of ? `Replay of ${entry.replay_of}` : entry ? SOURCE_LABEL[entry.source] ?? entry.source : undefined;
  return (
    <>
      {error ? <Problem>{error}</Problem> : null}
      {warnings.map((w) => <Inset key={w}>{w}</Inset>)}
      {bundle ? <CaseView key={caseId} bundle={bundle} themeKey={themeKey} source={source} decisions={decisions}
        crumbs={[{ label: "Case files", href: "#/cases" }, { label: `Alert ${bundle.case.alert.tx_id ?? caseId}` }]} />
        : !error ? <p className="app-loading">Loading case…</p> : null}
    </>
  );
}
