import { type ReactNode, useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { Bundle } from "./bundle";
import { AuditPanel } from "./components/AuditPanel";
import { CaseHeader, CaseSide, TypologyVotes } from "./components/CaseBoard";
import { DecisionBar, DecisionHistory, type Decisions } from "./components/DecisionBar";
import { ChecksPanel } from "./components/ChecksPanel";
import { MoneyGraph, type Selection } from "./components/MoneyGraph";
import { ObligationsPanel } from "./components/ObligationsPanel";
import { ReportView } from "./components/ReportView";
import { Trace } from "./components/Trace";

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
  /** breadcrumb and status line above the title */
  crumbs?: ReactNode;
  /** the analyst's decision buttons and history */
  decisions?: Decisions;
}

type Tab = "summary" | "log";

/** The case panels (board, money flow, audit, trace, report) for one bundle, with the replay
 *  cursor. Used by the replay page, the live investigation view and the finished case file. */
export function CaseView({ bundle, themeKey, startAt, live = false, source, crumbs, decisions }: Props) {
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
    const el = graphRef.current;
    if (el) {
      const r = el.getBoundingClientRect();
      if (r.top < 0 || r.bottom > window.innerHeight) el.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  }, [visibleTx, n, setCursor]);

  const focusAccount = useCallback((id: string) => {
    setSelection({ type: "account", id });
    setFocusKey((k) => k + 1);
  }, []);

  const nDenied = bundle.trace.events.filter((e) => e.kind === "tool_call" && e.decision === "deny").length;
  return (
    <>
      <CaseHeader bundle={bundle} crumbs={crumbs} onSelectTx={focusTx} onSelectAccount={focusAccount}
        actions={decisions ? <DecisionBar d={decisions} /> : null}
        decided={decisions?.state?.decision?.decision ?? null} />
      <nav className="tabs" role="tablist">
        <button role="tab" aria-selected={tab === "summary"} className={`tab ${tab === "summary" ? "on" : ""}`} onClick={() => setTab("summary")}>Summary</button>
        <button role="tab" aria-selected={tab === "log"} className={`tab ${tab === "log" ? "on" : ""}`} onClick={() => setTab("log")}>
          Investigation log{nDenied ? <span className="bad"> ({nDenied} denied)</span> : null}
        </button>
      </nav>
      {tab === "summary" ? (
        <div className="layout">
          <div>
            <ReportView bundle={bundle} onCite={focusTx} onAccount={focusAccount}
              selectedTx={selection?.type === "tx" ? selection.id : null} />
            <section className="section" ref={graphRef}>
              <MoneyGraph bundle={bundle} visibleTx={visibleTx} freshTx={freshTx} cursor={cursor}
                selection={selection}
                focusKey={focusKey} themeKey={themeKey}
                onSelect={(s, fromGraph) => { setSelection(s); if (!fromGraph) setFocusKey((k) => k + 1); }}
                onJumpToEvent={(idx) => { setPlaying(false); setCursor(idx + 1); setTab("log"); }} />
            </section>
            <ObligationsPanel bundle={bundle} onSelectAccount={focusAccount} />
          </div>
          <aside className="side">
            {decisions ? (
              <section className="section">
                <div className="section-h"><h2>Decision</h2></div>
                <DecisionHistory d={decisions} />
              </section>
            ) : null}
            <CaseSide bundle={bundle} source={source} />
          </aside>
        </div>
      ) : (
        <div className="layout">
          <div>
            <Trace bundle={bundle} cursor={cursor} setCursor={setCursor} playing={playing}
              setPlaying={setPlaying} speed={speed} setSpeed={setSpeed} speeds={SPEEDS}
              onSelectTx={focusTx} live={live} />
          </div>
          <aside className="side">
            <TypologyVotes bundle={bundle} />
            <ChecksPanel bundle={bundle} />
            <AuditPanel audit={bundle.audit} live={live} />
          </aside>
        </div>
      )}
    </>
  );
}
