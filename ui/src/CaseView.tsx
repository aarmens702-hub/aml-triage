import type React from "react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { Bundle } from "./bundle";
import { AuditPanel } from "./components/AuditPanel";
import { CaseDetails, CaseHeader, TypologyVotes } from "./components/CaseBoard";
import { CaseOverview } from "./components/CaseOverview";
import { DecisionHistory, useDecisionControls, type Decisions } from "./components/DecisionBar";
import { ChecksPanel } from "./components/ChecksPanel";
import { MoneyGraph, type Selection } from "./components/MoneyGraph";
import { ObligationsPanel } from "./components/ObligationsPanel";
import { ReportView } from "./components/ReportView";
import { Trace } from "./components/Trace";
import { buildNames, NamesContext } from "./names";

const STEP_MS = 800;
export const SPEEDS = [0.5, 1, 2, 4, 8];

function readSpeed(): number {
  const q = Number(new URLSearchParams(window.location.search).get("speed"));
  return SPEEDS.includes(q) ? q : 1;
}

interface Props {
  bundle: Bundle;
  themeKey: string;
  /** replay: open at this step (default: fully replayed) */
  startAt?: number;
  /** live: the cursor follows new events unless the analyst scrubs back */
  live?: boolean;
  /** where the case comes from (recorded run, fixture, workspace run), shown in the details */
  source?: string;
  /** breadcrumbs above the title */
  crumbs?: { label: string; href?: string }[];
  /** a line under the header (live run progress) */
  status?: React.ReactNode;
  /** the analyst's decision buttons and history */
  decisions?: Decisions;
  /** a run still going: the summary shows the money so far and no findings */
  pending?: boolean;
}

type Tab = "summary" | "log";

/** The case panels (board, money flow, audit, trace, report) for one bundle, with the replay
 *  cursor. Used by the replay page, the live investigation view and the finished case file. */
export function CaseView({ bundle, themeKey, startAt, live = false, source, crumbs, status, decisions, pending = false }: Props) {
  const n = bundle.trace.events.length;
  const [cursor, setCursorRaw] = useState(() =>
    startAt != null && startAt > 0 ? Math.min(n, Math.floor(startAt)) : n,
  );
  const [follow, setFollow] = useState(true);
  const [playing, setPlaying] = useState(false);
  const [speed, setSpeed] = useState(readSpeed);
  const [selection, setSelection] = useState<Selection>(null);
  const [focusKey, setFocusKey] = useState(0);
  const [tab, setTab] = useState<Tab>(startAt != null ? "log" : "summary");
  const graphRef = useRef<HTMLDivElement>(null);
  const [graphOpen, setGraphOpen] = useState(false);
  // the step list on the log tab: open while live, for a deep link, or after a jump from the graph
  const [stepsOpen, setStepsOpen] = useState(live || startAt != null);
  // after a citation or account click, show the graph and bring it into view once it has mounted
  const [revealGraph, setRevealGraph] = useState(0);
  useEffect(() => {
    if (!revealGraph) return;
    const id = window.requestAnimationFrame(() => graphRef.current?.scrollIntoView({ behavior: "smooth", block: "start" }));
    return () => window.cancelAnimationFrame(id);
  }, [revealGraph]);

  const setCursor = useCallback((c: number) => {
    setCursorRaw(c);
    if (live) setFollow(c >= n);
  }, [live, n]);

  // live: keep up with the stream while following
  useEffect(() => {
    if (live && follow && !playing) setCursorRaw(n);
  }, [live, follow, playing, n]);

  useEffect(() => {
    if (!playing) return;
    if (cursor >= n) {
      setPlaying(false);
      if (live) setFollow(true);
      return;
    }
    const id = window.setTimeout(() => setCursorRaw((c) => Math.min(n, c + 1)), STEP_MS / speed);
    return () => window.clearTimeout(id);
  }, [playing, cursor, n, speed, live]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement | null)?.tagName;
      if (tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA" || tag === "BUTTON") return;
      if (e.key === " ") {
        e.preventDefault();
        if (!playing && cursor >= n) setCursor(0);
        setPlaying((p) => !p);
      } else if (e.key === "ArrowRight") {
        setPlaying(false);
        setCursor(Math.min(n, cursor + 1));
      } else if (e.key === "ArrowLeft") {
        setPlaying(false);
        setCursor(Math.max(0, cursor - 1));
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [playing, cursor, n, setCursor]);

  const { visibleTx, freshTx } = useMemo(() => {
    const visible = new Set<number>();
    const fresh = new Set<number>();
    for (const t of bundle.graph.transactions) {
      // the alert is known from the start, even if a tool returns it again later
      if (t.is_alert || t.first_seen_event == null || t.first_seen_event < cursor) visible.add(t.tx_id);
      if (t.first_seen_event != null && t.first_seen_event === cursor - 1) fresh.add(t.tx_id);
    }
    return { visibleTx: visible, freshTx: fresh };
  }, [bundle, cursor]);

  const focusTx = useCallback((txId: number) => {
    if (!visibleTx.has(txId)) {
      setPlaying(false);
      setCursor(n);
    }
    setSelection({ type: "tx", id: txId });
    setFocusKey((k) => k + 1);
    setGraphOpen(true);
    setRevealGraph((k) => k + 1);
  }, [visibleTx, n, setCursor]);

  const focusAccount = useCallback((id: string) => {
    setSelection({ type: "account", id });
    setFocusKey((k) => k + 1);
    setGraphOpen(true);
    setRevealGraph((k) => k + 1);
  }, []);

  const nDenied = bundle.trace.events.filter((e) => e.kind === "tool_call" && e.decision === "deny").length;
  const controls = useDecisionControls(decisions);
  // a live run letters accounts in order of appearance, so names never shift mid-run
  const nameOf = useMemo(() => buildNames(bundle, live || pending ? "appearance" : "money"), [bundle, live, pending]);
  const hasHistory = !!decisions?.state?.records?.length;
  const tabLink = (t: Tab, label: React.ReactNode) => (
    <li className="moj-sub-navigation__item">
      <a className="moj-sub-navigation__link" href={window.location.hash || "#"} aria-current={tab === t ? "page" : undefined}
        onClick={(e) => { e.preventDefault(); e.currentTarget.blur(); setTab(t); }}>{label}</a>
    </li>
  );
  return (
    <NamesContext.Provider value={nameOf}>
      <CaseHeader bundle={bundle} crumbs={crumbs} actions={controls.buttons}
        decided={decisions?.state?.decision?.decision ?? null} assignee={decisions?.state?.assignee ?? null} />
      {status}
      {controls.panel}
      <nav className="moj-sub-navigation" aria-label="Case sections">
        <ul className="moj-sub-navigation__list">
          {tabLink("summary", "Summary")}
          {tabLink("log", <>Investigation log{nDenied ? ` (${nDenied} denied)` : ""}</>)}
        </ul>
      </nav>
      {tab === "summary" ? (
        <div className="govuk-grid-row">
          <div className={hasHistory ? "govuk-grid-column-two-thirds" : "govuk-grid-column-full app-readable"}>
            <CaseOverview bundle={bundle} pending={pending} />
            <details className="govuk-details govuk-!-margin-top-6">
              <summary className="govuk-details__summary">
                <span className="govuk-details__summary-text">Read the agents' full draft ({bundle.report.citations.length || bundle.report.checks.length} cited payments)</span>
              </summary>
              <div className="govuk-details__text">
                <ReportView bundle={bundle} onCite={focusTx} onAccount={focusAccount} nested
                  selectedTx={selection?.type === "tx" ? selection.id : null} />
              </div>
            </details>
            <details className="govuk-details" open={graphOpen} onToggle={(e) => setGraphOpen((e.currentTarget as HTMLDetailsElement).open)}>
              <summary className="govuk-details__summary">
                <span className="govuk-details__summary-text">Show the full money flow ({bundle.graph.accounts.length} accounts)</span>
              </summary>
              <div className="govuk-details__text" ref={graphRef}>
                {graphOpen ? (
                  <MoneyGraph bundle={bundle} visibleTx={visibleTx} freshTx={freshTx} cursor={cursor}
                    selection={selection}
                    focusKey={focusKey} themeKey={themeKey}
                    onSelect={(s, fromGraph) => { setSelection(s); if (!fromGraph) setFocusKey((k) => k + 1); }}
                    onJumpToEvent={(idx) => { setPlaying(false); setCursor(idx + 1); setStepsOpen(true); setTab("log"); }} />
                ) : null}
              </div>
            </details>
            {bundle.case.obligations ? (
              <details className="govuk-details">
                <summary className="govuk-details__summary">
                  <span className="govuk-details__summary-text">See every reporting duty</span>
                </summary>
                <div className="govuk-details__text">
                  <ObligationsPanel bundle={bundle} onSelectAccount={focusAccount} />
                </div>
              </details>
            ) : null}
          </div>
          {hasHistory && decisions ? (
            <div className="govuk-grid-column-one-third">
              <h2 className="govuk-heading-m">Decision history</h2>
              <DecisionHistory d={decisions} />
            </div>
          ) : null}
        </div>
      ) : (
        <div className="govuk-grid-row">
          <div className="govuk-grid-column-two-thirds">
            <Trace bundle={bundle} cursor={cursor} setCursor={setCursor} playing={playing}
              setPlaying={setPlaying} speed={speed} setSpeed={setSpeed} speeds={SPEEDS}
              onSelectTx={focusTx} live={live} stepsOpen={stepsOpen} setStepsOpen={setStepsOpen} />
          </div>
          <div className="govuk-grid-column-one-third">
            <TypologyVotes bundle={bundle} />
            <ChecksPanel bundle={bundle} />
            <AuditPanel audit={bundle.audit} live={live} />
            <CaseDetails bundle={bundle} source={source} />
          </div>
        </div>
      )}
    </NamesContext.Provider>
  );
}
