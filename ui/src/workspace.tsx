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
import { DECISION_LABEL as ANALYST_DECISION, REC_LABEL, ccy, score, shortAcct, shortDate, topShare } from "./format";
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
      setError(`Could not load the queue: ${e instanceof Error ? e.message : String(e)}`);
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
      setError(`Could not start: ${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setStarting(null);
    }
  };

  const cols = page?.columns ?? { calibrated_probability: false, reasons: false };
  const owners = !!page?.items.some((i) => i.assignee);
  return (
    <>
      {error ? <div className="notice bad" role="alert">{error}</div> : null}
      <div className="list-head">
        <h1 className="page-title">Alerts</h1>
        {page ? <span className="muted" style={{ fontSize: 16, marginTop: 6 }}>{page.total.toLocaleString()}</span> : null}
      </div>
      {health.busy || health.queued ? (
        <p className="muted" style={{ marginTop: -8, marginBottom: 20 }}>
          {health.busy ? "One investigation running." : ""} {health.queued ? `${health.queued} queued.` : ""}
        </p>
      ) : null}
      {!page ? <p className="loading">Loading…</p> : (
        <div className="table-wrap">
          <table className="table queue">
            <thead>
              <tr>
                <th>Amount</th>
                <th>Status</th>
                <th>Alert</th>
                <th>From</th>
                <th>To</th>
                <th>Date</th>
                <th>Model risk</th>
                {cols.reasons ? <th>Main signal</th> : null}
                {owners ? <th>Owner</th> : null}
                <th aria-label="Action" />
              </tr>
            </thead>
            <tbody>
              {page.items.map((i) => {
                const busy = ["queued", "running", "awaiting_review"].includes(i.status);
                return (
                  <tr key={i.alert_tx}>
                    <td className="amount">
                      {i.amount == null ? "–" : i.amount.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                      <span className="ccy">{ccy(i.currency)}</span>
                    </td>
                    <td>
                      {i.decision ? <span className={`badge ${i.decision === "escalate" ? "warn" : ""}`}>{ANALYST_DECISION[i.decision]}</span>
                        : i.status === "new" ? <span className="muted">New</span>
                        : <span className={`badge ${STATUS_TAG[i.status] ?? ""}`}>{STATUS_LABEL[i.status] ?? i.status}</span>}
                    </td>
                    <td>{i.alert_tx}<span className="muted"> {i.payment_format ?? ""}</span></td>
                    <td className="mono" title={i.from_account ?? ""}>{shortAcct(i.from_account)}</td>
                    <td className="mono" title={i.to_account ?? ""}>{shortAcct(i.to_account)}</td>
                    <td className="muted nowrap">{shortDate(i.timestamp)}</td>
                    <td title={`detector ${score(i.detector_score)} · re-ranker ${score(i.reranker_score)}${i.calibrated_probability != null ? ` · calibrated p ${(i.calibrated_probability * 100).toFixed(1)}%` : ""}`}>
                      {topShare(i.percentile)}
                    </td>
                    {cols.reasons ? (
                      <td className="driver" title={i.reasons.map((r) => r.text).join("\n")}>
                        {i.reasons.length ? shortReason(topReason(i.reasons).text) : "–"}
                      </td>
                    ) : null}
                    {owners ? <td className="muted">{i.assignee ?? ""}</td> : null}
                    <td className="actions">
                      {i.status === "case_file_ready" && i.case_id ? (
                        <button className="btn small" onClick={() => go(`#/case/${i.case_id}`)}>View case</button>
                      ) : busy && i.run_id ? (
                        <button className="btn small" onClick={() => go(`#/runs/${i.run_id}`)}>Watch</button>
                      ) : (
                        <button className="btn small" disabled={starting != null} onClick={() => void start(i.alert_tx)}>
                          {starting === i.alert_tx ? "Starting…" : "Investigate"}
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
      {page ? (
        <div className="pager">
          <span>{page.total ? `${(offset + 1).toLocaleString()}–${Math.min(page.total, offset + PAGE).toLocaleString()} of ${page.total.toLocaleString()} results` : "No results"}</span>
          <span style={{ display: "flex", gap: 8 }}>
            <button className="btn small" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE))}>Previous</button>
            <button className="btn small" disabled={offset + PAGE >= page.total} onClick={() => setOffset(offset + PAGE)}>Next</button>
          </span>
        </div>
      ) : null}
    </>
  );
}

/** The driver that is not the detector score itself (already behind the ranking). */
function topReason<T extends { text: string; feature: string | null }>(rs: T[]): T {
  return rs.find((r) => !/detector score/i.test(r.text)) ?? (rs[0] as T);
}

const STATUS_TAG: Record<string, string> = {
  new: "", queued: "", running: "info", awaiting_review: "info", case_file_ready: "info", error: "bad",
};

/** "sender money received in last 3 d: $66,610 (high); raises the score" ->
 *  "sender money received in last 3 d: $66,610" (the arrow carries the direction). */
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
  return (
    <>
      {error ? <div className="notice bad" role="alert">{error}</div> : null}
      {activeRuns.length ? (
        <section className="section" aria-labelledby="runs-h">
          <div className="section-h"><h2 id="runs-h">In progress</h2></div>
          <ul className="plain">
            {activeRuns.map((r) => (
              <li key={r.run_id}>
                <button className="linkish mono" onClick={() => go(`#/runs/${r.run_id}`)}>{r.run_id}</button>
                <span className="muted small"> alert {r.alert_tx}, {(STATUS_LABEL[r.status] ?? r.status).toLowerCase()}</span>
              </li>
            ))}
          </ul>
        </section>
      ) : null}
      <section aria-labelledby="cases-h">
        <div className="list-head">
          <h1 id="cases-h" className="page-title">Case files</h1>
          {cases ? <span className="muted" style={{ fontSize: 16, marginTop: 6 }}>{cases.length}</span> : null}
        </div>
        {!cases ? <p className="loading">Loading…</p> : cases.length === 0 ? <p className="muted">No case files yet.</p> : (
          <div className="table-wrap">
            <table className="table rows">
              <thead><tr><th>Status</th><th>Alert</th><th>Agents recommend</th><th>Owner</th><th>Source</th><th>Finished</th></tr></thead>
              <tbody>
                {cases.map((c) => (
                  <tr key={c.case_id} onClick={() => go(`#/case/${c.case_id}`)}>
                    <td>{c.decision ? <span className={`badge ${c.decision === "escalate" ? "warn" : ""}`}>{ANALYST_DECISION[c.decision]}</span>
                      : <span className="badge info">Awaiting decision</span>}</td>
                    <td><button className="linkish" onClick={(e) => { e.stopPropagation(); go(`#/case/${c.case_id}`); }}>{c.alert_tx ?? c.case_id}</button></td>
                    <td className="muted">{recLabel(c.recommendation)}</td>
                    <td className="muted">{c.assignee ?? ""}</td>
                    <td className="muted" title={c.replay_of ? `replay of ${c.replay_of}` : ""}>{SOURCE_LABEL[c.source] ?? c.source}{c.replay_of ? " (replay)" : ""}</td>
                    <td className="muted nowrap">{c.finished_at ? c.finished_at.slice(0, 16).replace("T", " ") : "–"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
      {failed.length ? (
        <section className="section" aria-labelledby="failed-h" style={{ marginTop: 32 }}>
          <div className="section-h"><h2 id="failed-h">Runs that failed</h2></div>
          <ul className="plain">
            {failed.map((r) => (
              <li key={r.run_id}>
                <button className="linkish mono" onClick={() => go(`#/runs/${r.run_id}`)}>{r.run_id}</button>
                <span className="muted small"> alert {r.alert_tx}: {r.error ?? "error"}</span>
              </li>
            ))}
          </ul>
        </section>
      ) : null}
    </>
  );
}

// ---- live run ---------------------------------------------------------------------------------

const OPTIONAL_STEPS = new Set<string>(["revise", "obligations", "vendor_screen"]);

function StepStrip({ meta }: { meta: RunMeta }) {
  const steps = STEP_ORDER.filter((s) => (s === "human_review" ? meta.review !== "none" : true))
    // revise, obligations and vendor_screen show once they ran (older recordings lack the last two)
    .filter((s) => !OPTIONAL_STEPS.has(s) || meta.steps[s]);
  const active = steps.find((s) => meta.steps[s] === "active");
  const done = steps.filter((s) => meta.steps[s] === "done").length;
  if (meta.status === "case_file_ready") return null;
  return (
    <span>Step {Math.min(steps.length, done + (active ? 1 : 0))} of {steps.length}{active ? `: ${active.replaceAll("_", " ")}` : ""}</span>
  );
}

function ReviewPanel({ meta, onDone }: { meta: RunMeta; onDone: () => void }) {
  const req = meta.reviewRequest;
  const [approver, setApprover] = useState("");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  if (!req || meta.review === "none") return null;
  const send = async (decision: string) => {
    setBusy(true);
    setError(null);
    try {
      await submitReview(meta.runId, decision, approver.trim(), note);
      onDone();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };
  const okApprover = /^[A-Za-z0-9_.:@-]{1,64}$/.test(approver.trim());
  return (
    <section className="section" aria-labelledby="review-h">
      <div className="section-h">
        <h2 id="review-h">Your review</h2>
      </div>
      <div>
      <p style={{ marginTop: 0 }}>
        The agents' draft recommendation is <strong>{recLabel(req.recommendation)}</strong>
        {req.n_open_issues != null ? <> with {req.n_open_issues} open issue{req.n_open_issues === 1 ? "" : "s"}</> : null}.
        Your decision is recorded in the audit chain.
      </p>
      <div className="review-form">
        <label>Approver id
          <input className="input" value={approver} onChange={(e) => setApprover(e.target.value)}
            placeholder="analyst-1" maxLength={64} />
        </label>
        <label>Note (optional)
          <textarea className="input" value={note} onChange={(e) => setNote(e.target.value)} maxLength={1000} rows={2} />
        </label>
      </div>
      <div className="review-actions">
        {req.options.map((o) => (
          <button key={o} className={`btn ${o === "accept" ? "primary" : ""}`} disabled={busy || !okApprover}
            onClick={() => void send(o)}>{DECISION_LABEL[o] ?? o}</button>
        ))}
      </div>
      {error ? <p className="bad small">{error}</p> : null}
      </div>
    </section>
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

  if (notFound) return <div className="notice bad" role="alert">No run {runId}. <button className="linkish" onClick={() => go("#/queue")}>Back to the queue</button></div>;

  const otherAlert = meta.replayOf && bundle.case.alert.tx_id != null && meta.alertTx != null && bundle.case.alert.tx_id !== meta.alertTx;
  return (
    <>
      {meta.error ? <div className="notice bad" role="alert">Run failed: {meta.error}</div> : null}
      {otherAlert ? <div className="notice">No recording for alert {meta.alertTx}; this replays alert {bundle.case.alert.tx_id}.</div> : null}
      <ReviewPanel meta={meta} onDone={() => undefined} />
      {meta.status === "queued" ? (
        <p className="loading">Queued{meta.position ? `, ${meta.position} ahead` : ""}. One investigation runs at a time.</p>
      ) : (
        <CaseView key={runId} bundle={bundle} themeKey={themeKey}
          source={meta.runner === "replay" ? `Replay of ${meta.replayOf ?? "a recorded run"}` : "Live run"}
          crumbs={<>
            <button className="linkish" onClick={() => go("#/queue")}>Alerts</button><span>/</span>
            <span className={`badge ${STATUS_TAG[meta.status] ?? ""}`}>{STATUS_LABEL[meta.status] ?? meta.status}</span>
            <StepStrip meta={meta} />
            {conn === "lost" ? <span className="bad">Connection lost, retrying</span> : null}
            {meta.status === "case_file_ready" && meta.caseId ? (
              <button className="btn small primary" onClick={() => go(`#/case/${meta.caseId}`)}>Open case file</button>
            ) : null}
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
        document.title = `${b.case.case_id} – Mailo`;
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
      {error ? <div className="notice bad" role="alert">{error}</div> : null}
      {warnings.map((w) => <div key={w} className="notice" role="note">{w}</div>)}
      {bundle ? <CaseView key={caseId} bundle={bundle} themeKey={themeKey} source={source} decisions={decisions}
        crumbs={<><button className="linkish" onClick={() => go("#/cases")}>Case files</button><span>/</span><span>{caseId}</span></>} />
        : !error ? <p className="loading">Loading case…</p> : null}
    </>
  );
}
