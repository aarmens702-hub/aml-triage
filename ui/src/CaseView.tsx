import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { Bundle } from "./bundle";
import { AuditPanel } from "./components/AuditPanel";
import { CaseBoard } from "./components/CaseBoard";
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
}

/** The case panels (board, money flow, audit, trace, report) for one bundle, with the replay
 *  cursor. Used by the replay page, the live investigation view and the finished case file. */
export function CaseView({ bundle, themeKey, startAt, live = false }: Props) {
  const n = bundle.trace.events.length;
  const [cursor, setCursorRaw] = useState(() =>
    startAt != null && startAt > 0 ? Math.min(n, Math.floor(startAt)) : n,
  );
  const [follow, setFollow] = useState(true);
  const [playing, setPlaying] = useState(false);
  const [speed, setSpeed] = useState(readSpeed);
  const [selection, setSelection] = useState<Selection>(null);
  const [focusKey, setFocusKey] = useState(0);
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

  return (
    <main className="grid">
      <div className="area-board">
        <CaseBoard bundle={bundle} onSelectTx={focusTx} onSelectAccount={focusAccount} />
      </div>
      <div className="area-graph" ref={graphRef}>
        <MoneyGraph bundle={bundle} visibleTx={visibleTx} freshTx={freshTx} cursor={cursor}
          selection={selection}
          focusKey={focusKey} themeKey={themeKey}
          onSelect={(s, fromGraph) => { setSelection(s); if (!fromGraph) setFocusKey((k) => k + 1); }}
          onJumpToEvent={(idx) => { setPlaying(false); setCursor(idx + 1); }} />
      </div>
      <div className="area-audit"><AuditPanel audit={bundle.audit} live={live} /></div>
      <div className="area-trace">
        <Trace bundle={bundle} cursor={cursor} setCursor={setCursor} playing={playing}
          setPlaying={setPlaying} speed={speed} setSpeed={setSpeed} speeds={SPEEDS}
          onSelectTx={focusTx} live={live} />
      </div>
      <div className="area-report">
        <ReportView bundle={bundle} onCite={focusTx}
          selectedTx={selection?.type === "tx" ? selection.id : null} />
      </div>
      <div className="area-obl"><ObligationsPanel bundle={bundle} onSelectAccount={focusAccount} /></div>
      <div className="area-checks"><ChecksPanel bundle={bundle} /></div>
    </main>
  );
}
