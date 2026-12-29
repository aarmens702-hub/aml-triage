// Analyst workspace screens: queue, live investigation, case files, optional review.
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  eventsUrl, getCase, getCases, getQueue, getRun, getRuns, startInvestigation, submitReview,
  type CaseEntry, type Health, type QueuePage, type RunInfo,
} from "./api";
import { parseBundle, safeRecommendation, type Bundle } from "./bundle";
import { CaseView } from "./CaseView";
import { REC_LABEL, money, score, shortAcct } from "./format";
import { STEP_ORDER, TERMINAL, foldEvents, type LiveEvent, type RunMeta } from "./live";

export const STATUS_LABEL: Record<string, string> = {
  new: "Not started",
  queued: "Queued",
  running: "Investigating",
  awaiting_review: "Awaiting review",
  case_file_ready: "Case file ready",
  error: "Run failed",
};

const DECISION_LABEL: Record<string, string> = {
  accept: "Accept the draft recommendation",
  escalate: "Escalate for review",
  low_priority: "Low priority for review",
  skip: "Skip review",
};

export const go = (hash: string) => { window.location.hash = hash; };

const recLabel = (r: string | null | undefined) =>
  r ? REC_LABEL[safeRecommendation(r).rec] : "–";

function RunnerNote({ health }: { health: Health }) {
  if (health.runner !== "replay") return null;
  return (
    <div className="banner" role="note">
      <strong>Demo runner.</strong> Investigations replay the recorded real runs as live events; no
      model is called. Alerts without a recording replay the default recorded case, and the run
      says which one.
    </div>
  );
}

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
  return (
    <>
      <RunnerNote health={health} />
      {error ? <div className="banner banner-bad" role="alert">{error}</div> : null}
      <section className="panel" aria-labelledby="queue-h">
        <div className="panel-head">
          <h2 id="queue-h">Alert queue</h2>
          <span className="muted small">
            ranked by the ML re-ranker{page ? ` · ${page.total.toLocaleString()} alerts` : ""}
            {health.busy ? " · one investigation running" : ""}
            {health.queued ? ` · ${health.queued} queued` : ""}
          </span>
          <span className="push muted small">ML triages · agents investigate · a person decides</span>
        </div>
        {!page ? <p className="muted">Loading…</p> : (
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th className="num">Rank</th>
                  <th>Alert</th>
                  <th>Payment</th>
                  <th className="num">Detector</th>
                  <th className="num">Re-ranker</th>
                  <th className="num">Pctl</th>
                  {cols.calibrated_probability ? <th className="num" title="isotonic-calibrated probability (model output, not evidence)">Calibrated p</th> : null}
                  {cols.reasons ? <th>Top reasons (model)</th> : null}
                  <th>Status</th>
                  <th aria-label="Action" />
                </tr>
              </thead>
              <tbody>
                {page.items.map((i) => (
                  <tr key={i.alert_tx}>
                    <td className="num mono">{i.rank.toLocaleString()}</td>
                    <td>
                      <div className="mono">tx {i.alert_tx}</div>
                      <div className="muted small mono" title={`${i.from_account ?? ""} → ${i.to_account ?? ""}`}>
                        {shortAcct(i.from_account)} → {shortAcct(i.to_account)}
                      </div>
                    </td>
                    <td>
                      <div>{money(i.amount, i.currency)}</div>
                      <div className="muted small">{i.payment_format ?? ""}{i.timestamp ? ` · ${i.timestamp.slice(0, 16)}` : ""}</div>
                    </td>
                    <td className="num mono">{score(i.detector_score)}</td>
                    <td className="num mono">{score(i.reranker_score)}</td>
                    <td className="num mono">{i.percentile == null ? "–" : i.percentile.toFixed(1)}</td>
                    {cols.calibrated_probability ? (
                      <td className="num mono">{i.calibrated_probability == null ? "–" : `${(i.calibrated_probability * 100).toFixed(1)}%`}</td>
                    ) : null}
                    {cols.reasons ? (
                      <td className="reasons small">
                        {i.reasons.length ? i.reasons.slice(0, 3).map((r, k) => (
                          <span key={k} className="chip" title={r.contribution != null ? `contribution ${r.contribution.toFixed(3)}` : undefined}>
                            {r.contribution != null ? (r.contribution >= 0 ? "▲ " : "▼ ") : ""}{r.text}
                          </span>
                        )) : <span className="muted">–</span>}
                      </td>
                    ) : null}
                    <td>
                      <span className={`chip st-${i.status}`}>{STATUS_LABEL[i.status] ?? i.status}</span>
                      {i.recorded && health.runner === "replay" ? <div className="muted small">recorded</div> : null}
                    </td>
                    <td className="actions">
                      {i.status === "case_file_ready" && i.case_id ? (
                        <button className="btn small" onClick={() => go(`#/case/${i.case_id}`)}>Case file</button>
                      ) : null}
                      {["queued", "running", "awaiting_review"].includes(i.status) && i.run_id ? (
                        <button className="btn small" onClick={() => go(`#/runs/${i.run_id}`)}>Watch</button>
                      ) : (
                        <button className="btn small primary" disabled={starting != null}
                          onClick={() => void start(i.alert_tx)}>
                          {starting === i.alert_tx ? "Starting…" : i.status === "new" ? "Investigate" : "Run again"}
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {page ? (
          <div className="pager">
            <button className="btn small" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE))}>← Previous</button>
            <span className="muted small">{page.total ? `${offset + 1}–${Math.min(page.total, offset + PAGE)} of ${page.total.toLocaleString()}` : "empty"}</span>
            <button className="btn small" disabled={offset + PAGE >= page.total} onClick={() => setOffset(offset + PAGE)}>Next →</button>
          </div>
        ) : null}
      </section>
    </>
  );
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
      {error ? <div className="banner banner-bad" role="alert">{error}</div> : null}
      {activeRuns.length ? (
        <section className="panel stack" aria-labelledby="runs-h">
          <div className="panel-head"><h2 id="runs-h">In progress</h2></div>
          <ul className="plain">
            {activeRuns.map((r) => (
              <li key={r.run_id}>
                <button className="linkish mono" onClick={() => go(`#/runs/${r.run_id}`)}>{r.run_id}</button>
                <span className="muted small"> · alert tx {r.alert_tx} · {STATUS_LABEL[r.status] ?? r.status}</span>
              </li>
            ))}
          </ul>
        </section>
      ) : null}
      <section className="panel stack" aria-labelledby="cases-h">
        <div className="panel-head">
          <h2 id="cases-h">Case files</h2>
          <span className="muted small">drafts for a person to decide; nothing is filed automatically</span>
        </div>
        {!cases ? <p className="muted">Loading…</p> : cases.length === 0 ? <p className="muted">No case files yet.</p> : (
          <div className="table-wrap">
            <table className="table">
              <thead><tr><th>Case</th><th>Source</th><th>Alert</th><th>Draft recommendation</th><th>Finished</th></tr></thead>
              <tbody>
                {cases.map((c) => (
                  <tr key={c.case_id}>
                    <td><button className="linkish mono" onClick={() => go(`#/case/${c.case_id}`)}>{c.case_id}</button>
                      {c.replay_of ? <div className="muted small">replay of {c.replay_of}</div> : null}</td>
                    <td>{SOURCE_LABEL[c.source] ?? c.source}</td>
                    <td className="mono">{c.alert_tx != null ? `tx ${c.alert_tx}` : "–"}</td>
                    <td>{recLabel(c.recommendation)}</td>
                    <td className="muted small">{c.finished_at ? c.finished_at.slice(0, 16).replace("T", " ") : "–"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
      {failed.length ? (
        <section className="panel stack" aria-labelledby="failed-h">
          <div className="panel-head"><h2 id="failed-h">Runs that failed</h2></div>
          <ul className="plain">
            {failed.map((r) => (
              <li key={r.run_id}>
                <button className="linkish mono" onClick={() => go(`#/runs/${r.run_id}`)}>{r.run_id}</button>
                <span className="muted small"> · alert tx {r.alert_tx} · {r.error ?? "error"}</span>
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
  return (
    <ol className="steps" aria-label="Workflow steps">
      {steps.map((s) => {
        const st = meta.steps[s] ?? "pending";
        return <li key={s} className={`stp stp-${st}`} aria-current={st === "active" ? "step" : undefined}>
          {s.replaceAll("_", " ")}
        </li>;
      })}
    </ol>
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
    <section className="panel review" aria-labelledby="review-h">
      <div className="panel-head">
        <h2 id="review-h">Analyst review</h2>
        <span className="muted small">review = {meta.review}</span>
      </div>
      <p>
        The agents' draft recommendation is <strong>{recLabel(req.recommendation)}</strong>
        {req.n_open_issues != null ? <> with {req.n_open_issues} open issue{req.n_open_issues === 1 ? "" : "s"}</> : null}.
        Your decision is recorded in the case's audit chain. Nothing is filed automatically.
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

  if (notFound) return <div className="banner banner-bad" role="alert">No run {runId}. <button className="linkish" onClick={() => go("#/queue")}>Back to the queue</button></div>;

  return (
    <>
      <div className="runbar">
        <button className="btn small ghost" onClick={() => go("#/queue")}>← Queue</button>
        <div>
          <div className="mono small">{meta.caseId ?? runId}</div>
          <div className="muted small">
            alert tx {meta.alertTx ?? "?"} · {STATUS_LABEL[meta.status] ?? meta.status}
            {meta.status === "queued" && meta.position ? ` · ${meta.position} ahead` : ""}
            {conn === "lost" ? " · connection lost, retrying" : ""}
          </div>
        </div>
        {meta.status === "case_file_ready" && meta.caseId ? (
          <button className="btn primary push" onClick={() => go(`#/case/${meta.caseId}`)}>Open case file →</button>
        ) : null}
      </div>
      {meta.runner === "replay" ? (
        <div className="banner" role="note">
          <strong>Demo runner.</strong> Replaying the recorded run {meta.replayOf ?? ""} as live events; no model is
          called{meta.replayOf && bundle.case.alert.tx_id != null && meta.alertTx != null && bundle.case.alert.tx_id !== meta.alertTx
            ? <>. This alert (tx {meta.alertTx}) has no recording, so the board shows the recorded alert tx {bundle.case.alert.tx_id}</>
            : null}.
        </div>
      ) : null}
      {meta.error ? <div className="banner banner-bad" role="alert"><strong>Run failed.</strong> {meta.error}</div> : null}
      <StepStrip meta={meta} />
      <ReviewPanel meta={meta} onDone={() => undefined} />
      {meta.status === "queued" ? (
        <p className="loading muted">Queued: one investigation runs at a time on this laptop.</p>
      ) : (
        <CaseView key={runId} bundle={bundle} themeKey={themeKey} live={!TERMINAL.has(events[events.length - 1]?.type ?? "")} />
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
        document.title = `${b.case.case_id} · Mailo workspace`;
        const list = await getCases().catch(() => ({ cases: [] as CaseEntry[] }));
        setEntry(list.cases.find((c) => c.case_id === caseId) ?? null);
      } catch (e) {
        setError(`Could not load case ${caseId}: ${e instanceof Error ? e.message : String(e)}`);
      }
    })();
  }, [caseId]);
  return (
    <>
      <div className="runbar">
        <button className="btn small ghost" onClick={() => go("#/cases")}>← Case files</button>
        <div>
          <div className="mono small">{caseId}</div>
          <div className="muted small">
            Case file · draft recommendation {bundle ? recLabel(bundle.case.recommendation) : "…"} · a person decides
          </div>
        </div>
      </div>
      {entry?.replay_of ? (
        <div className="banner" role="note"><strong>Demo runner.</strong> This case file is a replay of the recorded run {entry.replay_of}.</div>
      ) : null}
      {bundle?.fixture ? <div className="banner" role="note"><strong>Synthetic fixture.</strong> Hand-made demo data, not a recorded run.</div> : null}
      {error ? <div className="banner banner-bad" role="alert">{error}</div> : null}
      {warnings.map((w) => <div key={w} className="banner" role="note">{w}</div>)}
      {bundle ? <CaseView key={caseId} bundle={bundle} themeKey={themeKey} /> : !error ? <p className="loading muted">Loading case…</p> : null}
    </>
  );
}
